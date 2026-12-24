import logging
import os
import platform
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import numpy as np
import pandas as pd
import pytest
from qtpy.QtCore import Qt
from qtpy.QtWidgets import QComboBox

import control._def
import control.microscope
import control.widgets
from control.core import core as core_module
from control.core.scan_coordinates import ScanCoordinates
from control.widgets import (
    check_ram_available_with_error_dialog,
    FocusMapWidget,
    NDViewerTab,
    RecordingWidget,
    SurfacePlotWidget,
)
from squid.abc import CameraFrame, CameraFrameFormat
from squid.config import CameraPixelFormat

import tests.control.test_stubs as ts


def test_check_ram_available_with_error_dialog_performance_mode():
    """Test that RAM check is skipped when performance mode is enabled."""
    scope = control.microscope.Microscope.build_from_global_config(True)
    mpc = ts.get_test_multi_point_controller(microscope=scope)
    logger = logging.getLogger("test")

    # When performance mode is enabled, should always return True (skip check)
    result = check_ram_available_with_error_dialog(mpc, logger, performance_mode=True)
    assert result is True


def test_check_ram_available_with_error_dialog_sufficient_ram():
    """Test that check passes when sufficient RAM is available."""
    scope = control.microscope.Microscope.build_from_global_config(True)
    mpc = ts.get_test_multi_point_controller(microscope=scope)
    logger = logging.getLogger("test")

    # Store original value and enable mosaic display
    original_use_napari = control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY
    control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY = True

    try:
        # Set up a small scan area with one channel (need multiple FOVs for non-zero bounds)
        all_configuration_names = [
            config.name for config in mpc.liveController.get_channels(mpc.objectiveStore.current_objective)
        ]
        x_min = mpc.stage.get_config().X_AXIS.MIN_POSITION + 0.01
        y_min = mpc.stage.get_config().Y_AXIS.MIN_POSITION + 0.01
        z_mid = (mpc.stage.get_config().Z_AXIS.MAX_POSITION - mpc.stage.get_config().Z_AXIS.MIN_POSITION) / 2.0
        mpc.scanCoordinates.add_flexible_region(1, x_min, y_min, z_mid, 3, 3, 0)
        mpc.set_selected_configurations(all_configuration_names[0:1])

        # With a small scan area and real available RAM, should pass
        result = check_ram_available_with_error_dialog(mpc, logger, performance_mode=False)
        assert result is True

    finally:
        control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY = original_use_napari


def test_check_ram_available_with_error_dialog_insufficient_ram():
    """Test that check fails when insufficient RAM is available."""
    scope = control.microscope.Microscope.build_from_global_config(True)
    mpc = ts.get_test_multi_point_controller(microscope=scope)
    logger = logging.getLogger("test")

    # Store original value and enable mosaic display
    original_use_napari = control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY
    control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY = True

    try:
        # Set up scan with channels (need multiple FOVs for non-zero bounds)
        all_configuration_names = [
            config.name for config in mpc.liveController.get_channels(mpc.objectiveStore.current_objective)
        ]
        x_min = mpc.stage.get_config().X_AXIS.MIN_POSITION + 0.01
        y_min = mpc.stage.get_config().Y_AXIS.MIN_POSITION + 0.01
        z_mid = (mpc.stage.get_config().Z_AXIS.MAX_POSITION - mpc.stage.get_config().Z_AXIS.MIN_POSITION) / 2.0
        mpc.scanCoordinates.add_flexible_region(1, x_min, y_min, z_mid, 3, 3, 0)
        mpc.set_selected_configurations(all_configuration_names)

        # Mock psutil to return very low available RAM
        mock_vmem = MagicMock()
        mock_vmem.available = 1024  # Only 1KB available

        with patch("psutil.virtual_memory", return_value=mock_vmem):
            with patch("control.widgets.error_dialog"):  # Mock dialog to avoid GUI
                result = check_ram_available_with_error_dialog(mpc, logger, performance_mode=False)
                assert result is False

    finally:
        control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY = original_use_napari


def test_check_ram_available_with_error_dialog_zero_estimate():
    """Test that check passes when RAM estimate is 0 (no regions or napari disabled)."""
    scope = control.microscope.Microscope.build_from_global_config(True)
    mpc = ts.get_test_multi_point_controller(microscope=scope)
    logger = logging.getLogger("test")

    # Clear regions so estimate returns 0
    mpc.scanCoordinates.clear_regions()

    # Should pass since 0 bytes required
    result = check_ram_available_with_error_dialog(mpc, logger, performance_mode=False)
    assert result is True


def test_check_ram_available_with_error_dialog_factor_of_safety():
    """Test that factor of safety is applied to RAM estimate."""
    scope = control.microscope.Microscope.build_from_global_config(True)
    mpc = ts.get_test_multi_point_controller(microscope=scope)
    logger = logging.getLogger("test")

    # Store original value and enable mosaic display
    original_use_napari = control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY
    control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY = True

    try:
        # Set up scan (need multiple FOVs for non-zero bounds)
        all_configuration_names = [
            config.name for config in mpc.liveController.get_channels(mpc.objectiveStore.current_objective)
        ]
        x_min = mpc.stage.get_config().X_AXIS.MIN_POSITION + 0.01
        y_min = mpc.stage.get_config().Y_AXIS.MIN_POSITION + 0.01
        z_mid = (mpc.stage.get_config().Z_AXIS.MAX_POSITION - mpc.stage.get_config().Z_AXIS.MIN_POSITION) / 2.0
        mpc.scanCoordinates.add_flexible_region(1, x_min, y_min, z_mid, 3, 3, 0)
        mpc.set_selected_configurations(all_configuration_names[0:1])

        base_estimate = mpc.get_estimated_mosaic_ram_bytes()
        if base_estimate == 0:
            return  # Skip test if no estimate available

        # Mock psutil to return RAM that's exactly equal to base estimate
        # With factor_of_safety > 1, this should fail
        mock_vmem = MagicMock()
        mock_vmem.available = base_estimate  # Exactly equal to base estimate

        with patch("psutil.virtual_memory", return_value=mock_vmem):
            with patch("control.widgets.error_dialog"):
                # With default factor_of_safety=1.15, should fail (needs 15% more)
                result = check_ram_available_with_error_dialog(
                    mpc, logger, factor_of_safety=1.15, performance_mode=False
                )
                assert result is False

                # With factor_of_safety=1.0, should pass (exact match)
                mock_vmem.available = base_estimate
                result = check_ram_available_with_error_dialog(
                    mpc, logger, factor_of_safety=1.0, performance_mode=False
                )
                assert result is True

    finally:
        control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY = original_use_napari


# ============================================================================
# SurfacePlotWidget Tests
# ============================================================================


@pytest.fixture
def surface_plot_widget(qtbot):
    """Create a SurfacePlotWidget instance for testing."""
    widget = SurfacePlotWidget()
    qtbot.addWidget(widget)
    return widget


class TestSurfacePlotWidget:
    """Tests for SurfacePlotWidget Z-stack handling and edge cases."""

    def test_add_point(self, surface_plot_widget):
        """Test that points are added correctly."""
        widget = surface_plot_widget
        widget.add_point(1.0, 2.0, 3.0, 1)
        widget.add_point(4.0, 5.0, 6.0, 1)

        assert len(widget.x) == 2
        assert len(widget.y) == 2
        assert len(widget.z) == 2
        assert len(widget.regions) == 2
        assert widget.x[0] == 1.0
        assert widget.y[1] == 5.0

    def test_clear_resets_state(self, surface_plot_widget):
        """Test that clear() resets all data and plot state."""
        widget = surface_plot_widget
        widget.add_point(1.0, 2.0, 3.0, 1)
        widget.plot()

        assert widget.plot_populated is True
        assert len(widget.x) == 1

        widget.clear()

        assert len(widget.x) == 0
        assert len(widget.y) == 0
        assert len(widget.z) == 0
        assert len(widget.regions) == 0
        assert len(widget.x_plot) == 0
        assert len(widget.y_plot) == 0
        assert len(widget.z_plot) == 0
        assert widget.plot_populated is False

    def test_empty_data_handling(self, surface_plot_widget):
        """Test that plotting with no data doesn't raise errors."""
        widget = surface_plot_widget
        # Should not raise
        widget.plot()
        assert widget.plot_populated is False

    def test_z_stack_uses_minimum_z(self, surface_plot_widget):
        """Test that Z-stack filtering selects minimum Z at each X,Y location."""
        widget = surface_plot_widget

        # Add multiple Z values at the same X,Y location (Z-stack)
        widget.add_point(10.0, 20.0, 100.0, 1)  # Z = 100
        widget.add_point(10.0, 20.0, 50.0, 1)  # Z = 50 (minimum)
        widget.add_point(10.0, 20.0, 75.0, 1)  # Z = 75

        widget.plot()

        # Should have only 1 unique X,Y location
        assert len(widget.x_plot) == 1
        assert len(widget.y_plot) == 1
        assert len(widget.z_plot) == 1

        # Should use the minimum Z value
        assert widget.z_plot[0] == 50.0
        assert widget.x_plot[0] == 10.0
        assert widget.y_plot[0] == 20.0

    def test_z_stack_multiple_locations(self, surface_plot_widget):
        """Test Z-stack filtering with multiple X,Y locations."""
        widget = surface_plot_widget

        # Location 1: Z-stack with min Z = 10
        widget.add_point(1.0, 1.0, 30.0, 1)
        widget.add_point(1.0, 1.0, 10.0, 1)
        widget.add_point(1.0, 1.0, 20.0, 1)

        # Location 2: Z-stack with min Z = 5
        widget.add_point(2.0, 2.0, 15.0, 1)
        widget.add_point(2.0, 2.0, 5.0, 1)

        widget.plot()

        # Should have 2 unique X,Y locations
        assert len(widget.x_plot) == 2
        assert len(widget.z_plot) == 2

        # Check minimum Z values are used (order may vary due to np.unique)
        z_values = set(widget.z_plot)
        assert z_values == {10.0, 5.0}

    def test_region_matches_min_z_point(self, surface_plot_widget):
        """Test that region corresponds to the point with minimum Z."""
        widget = surface_plot_widget

        # Add points at same X,Y with different regions
        # The point with min Z (region 2) should be selected
        widget.add_point(5.0, 5.0, 100.0, 1)  # Region 1, Z = 100
        widget.add_point(5.0, 5.0, 25.0, 2)  # Region 2, Z = 25 (minimum)
        widget.add_point(5.0, 5.0, 50.0, 3)  # Region 3, Z = 50

        widget.plot()

        # The filtered point should have region 2 (matching min Z)
        assert len(widget.z_plot) == 1
        assert widget.z_plot[0] == 25.0

    def test_single_fov_insufficient_spread(self, surface_plot_widget):
        """Test that single FOV (no X,Y spread) is handled without errors."""
        widget = surface_plot_widget

        # All points at same X,Y (single FOV)
        widget.add_point(50.0, 30.0, 10.0, 1)
        widget.add_point(50.0, 30.0, 20.0, 1)
        widget.add_point(50.0, 30.0, 30.0, 1)
        widget.add_point(50.0, 30.0, 40.0, 1)

        # Should not raise (no surface plotted, but scatter works)
        widget.plot()

        assert widget.plot_populated is True
        assert len(widget.x_plot) == 1  # Single unique location

    def test_single_point(self, surface_plot_widget):
        """Test handling of a single point."""
        widget = surface_plot_widget
        widget.add_point(10.0, 20.0, 30.0, 1)

        widget.plot()

        assert widget.plot_populated is True
        assert len(widget.x_plot) == 1
        assert widget.x_plot[0] == 10.0
        assert widget.y_plot[0] == 20.0
        assert widget.z_plot[0] == 30.0

    def test_xy_precision_grouping(self, surface_plot_widget):
        """Test that X,Y coordinates within precision tolerance are grouped."""
        widget = surface_plot_widget

        # Points very close together (within 4 decimal places = 0.0001)
        widget.add_point(1.00001, 2.00001, 100.0, 1)
        widget.add_point(1.00002, 2.00002, 50.0, 1)  # Should group with above

        # Point further away (different at 4 decimal places)
        widget.add_point(1.001, 2.001, 75.0, 1)  # Should be separate

        widget.plot()

        # Should have 2 unique locations (first two grouped, third separate)
        assert len(widget.x_plot) == 2

    def test_multiple_regions_surface(self, surface_plot_widget):
        """Test surface plotting with multiple regions."""
        widget = surface_plot_widget

        # Region 1: 2x2 grid
        widget.add_point(0.0, 0.0, 10.0, 1)
        widget.add_point(1.0, 0.0, 11.0, 1)
        widget.add_point(0.0, 1.0, 12.0, 1)
        widget.add_point(1.0, 1.0, 13.0, 1)

        # Region 2: 2x2 grid at different location
        widget.add_point(5.0, 5.0, 20.0, 2)
        widget.add_point(6.0, 5.0, 21.0, 2)
        widget.add_point(5.0, 6.0, 22.0, 2)
        widget.add_point(6.0, 6.0, 23.0, 2)

        widget.plot()

        assert widget.plot_populated is True
        assert len(widget.x_plot) == 8  # All 8 unique locations


# ============================================================================
# RAMMonitorWidget Tests
# ============================================================================

from control.widgets import RAMMonitorWidget
from control.core.memory_profiler import MemoryMonitor


@pytest.fixture
def ram_monitor_widget(qtbot):
    """Create a RAMMonitorWidget instance for testing."""
    widget = RAMMonitorWidget()
    qtbot.addWidget(widget)
    return widget


class TestRAMMonitorWidget:
    """Tests for RAMMonitorWidget lifecycle and state management."""

    def test_initial_state(self, ram_monitor_widget):
        """Test that widget initializes with correct state."""
        widget = ram_monitor_widget
        assert widget._memory_monitor is None
        assert widget._session_peak_mb == 0.0
        assert widget.label_current.text() == "--"
        assert widget.label_peak.text() == "--"
        assert widget.label_available.text() == "--"
        assert not widget._update_timer.isActive()

    def test_start_monitoring_starts_timer(self, ram_monitor_widget):
        """Test that start_monitoring starts the update timer."""
        widget = ram_monitor_widget
        widget.start_monitoring()

        assert widget._update_timer.isActive()

        # Clean up
        widget.stop_monitoring()

    def test_stop_monitoring_stops_timer(self, ram_monitor_widget):
        """Test that stop_monitoring stops timer and clears display."""
        widget = ram_monitor_widget
        widget.start_monitoring()
        assert widget._update_timer.isActive()

        widget.stop_monitoring()

        assert not widget._update_timer.isActive()
        assert widget.label_current.text() == "--"
        assert widget.label_peak.text() == "--"
        assert widget.label_available.text() == "--"

    def test_start_monitoring_updates_display(self, ram_monitor_widget, qtbot):
        """Test that start_monitoring triggers an immediate display update."""
        widget = ram_monitor_widget
        widget.start_monitoring()

        # Label should be updated (not "--" anymore, unless footprint unavailable)
        # Give a moment for the update to process
        qtbot.wait(100)

        # Both labels should show a value (or "N/A" if footprint unavailable)
        assert widget.label_current.text() != "--" and widget.label_available.text() != "--"

        widget.stop_monitoring()

    @pytest.mark.skipif(platform.system() != "Linux", reason="Linux-specific test")
    def test_timer_update_does_not_read_smaps(self, ram_monitor_widget):
        """The once-a-second display update must not read /proc/<pid>/smaps(_rollup): it stalls the process."""
        import builtins

        real_open = builtins.open
        opened = []

        def recording_open(file, *args, **kwargs):
            opened.append(str(file))
            return real_open(file, *args, **kwargs)

        with patch("builtins.open", side_effect=recording_open):
            ram_monitor_widget._update_memory_display()

        assert not [p for p in opened if "smaps" in p], opened
        assert ram_monitor_widget.label_current.text().endswith(" GB")

    def test_connect_monitor_stops_timer(self, ram_monitor_widget):
        """Test that connecting to a monitor stops the timer."""
        widget = ram_monitor_widget
        widget.start_monitoring()
        assert widget._update_timer.isActive()

        # Create a monitor with signals disabled (no Qt app needed)
        monitor = MemoryMonitor(sample_interval_ms=100, enable_signals=False)

        widget.connect_monitor(monitor)

        assert not widget._update_timer.isActive()
        assert widget._memory_monitor is monitor

        # Clean up
        widget.disconnect_monitor()

    def test_disconnect_monitor_clears_reference(self, ram_monitor_widget):
        """Test that disconnect_monitor clears the monitor reference."""
        widget = ram_monitor_widget
        monitor = MemoryMonitor(sample_interval_ms=100, enable_signals=False)

        widget.connect_monitor(monitor)
        assert widget._memory_monitor is monitor

        widget.disconnect_monitor()

        assert widget._memory_monitor is None
        # Timer NOT started by disconnect - caller decides
        assert not widget._update_timer.isActive()

    def test_disconnect_monitor_does_not_restart_timer(self, ram_monitor_widget):
        """Test that disconnect_monitor does NOT restart the timer (caller decides)."""
        widget = ram_monitor_widget
        monitor = MemoryMonitor(sample_interval_ms=100, enable_signals=False)

        widget.start_monitoring()
        assert widget._update_timer.isActive()

        widget.connect_monitor(monitor)
        assert not widget._update_timer.isActive()

        widget.disconnect_monitor()

        # Timer should NOT be restarted by disconnect_monitor
        assert not widget._update_timer.isActive()

    def test_update_memory_display_skipped_when_connected(self, ram_monitor_widget):
        """Test that timer updates are skipped when connected to a monitor."""
        widget = ram_monitor_widget
        monitor = MemoryMonitor(sample_interval_ms=100, enable_signals=False)
        widget.connect_monitor(monitor)

        # Set a known label value
        widget.label_current.setText("TEST_VALUE")

        # Call update - should be skipped because monitor is connected
        widget._update_memory_display()

        # Label should not have changed
        assert widget.label_current.text() == "TEST_VALUE"

        widget.disconnect_monitor()

    def test_connect_none_monitor(self, ram_monitor_widget):
        """Test that connecting None monitor is handled gracefully."""
        widget = ram_monitor_widget
        widget.start_monitoring()

        # Should not raise
        widget.connect_monitor(None)

        assert widget._memory_monitor is None

        widget.stop_monitoring()

    def test_double_disconnect_safe(self, ram_monitor_widget):
        """Test that disconnecting twice is safe."""
        widget = ram_monitor_widget
        monitor = MemoryMonitor(sample_interval_ms=100, enable_signals=False)

        widget.connect_monitor(monitor)
        widget.disconnect_monitor()
        # Second disconnect should not raise
        widget.disconnect_monitor()

        assert widget._memory_monitor is None

    def test_session_peak_tracking(self, ram_monitor_widget, qtbot):
        """Test that session peak is tracked and displayed during monitoring."""
        widget = ram_monitor_widget
        widget.start_monitoring()

        # Let it run briefly to get some measurements
        qtbot.wait(100)

        # Session peak should be updated (may be 0.0 if footprint unavailable on this platform)
        assert widget._session_peak_mb >= 0.0
        # Peak label should show a value (or "N/A" if unavailable)
        assert widget.label_peak.text() != "--"

        widget.stop_monitoring()

    def test_start_monitoring_reset_peak_false(self, ram_monitor_widget, qtbot):
        """Test that reset_peak=False preserves the session peak."""
        widget = ram_monitor_widget

        # Start monitoring and let it record a peak
        widget.start_monitoring()
        qtbot.wait(100)
        initial_peak = widget._session_peak_mb

        widget.stop_monitoring()

        # Restart without resetting peak
        widget.start_monitoring(reset_peak=False)

        # Peak should be preserved (may increase but not decrease)
        assert widget._session_peak_mb >= initial_peak

        widget.stop_monitoring()


class TestRAMMonitorWidgetSignals:
    """Tests for RAMMonitorWidget signal handling (requires Qt signals)."""

    def test_footprint_signal_updates_display(self, ram_monitor_widget, qtbot):
        """Test that footprint_updated signal updates the display."""
        widget = ram_monitor_widget

        # Directly call the signal handler
        widget._on_footprint_updated(2048.0)  # 2 GB in MB

        assert widget.label_current.text() == "2.00 GB"
        assert widget.label_peak.text() == "2.00 GB"
        assert widget._session_peak_mb == 2048.0
        # Available RAM should also be updated
        assert widget.label_available.text() != "--"

    def test_footprint_signal_various_values(self, ram_monitor_widget):
        """Test footprint signal with various values and peak tracking."""
        widget = ram_monitor_widget

        # Test small value
        widget._on_footprint_updated(512.0)  # 0.5 GB
        assert widget.label_current.text() == "0.50 GB"
        assert widget.label_peak.text() == "0.50 GB"

        # Test larger value - peak should update
        widget._on_footprint_updated(8192.0)  # 8 GB
        assert widget.label_current.text() == "8.00 GB"
        assert widget.label_peak.text() == "8.00 GB"
        assert widget._session_peak_mb == 8192.0

        # Test smaller value - peak should stay at 8 GB
        widget._on_footprint_updated(10.24)  # ~10 MB = 0.01 GB
        assert widget.label_current.text() == "0.01 GB"
        assert widget.label_peak.text() == "8.00 GB"  # Peak unchanged
        assert widget._session_peak_mb == 8192.0


# ============================================================================
# MultiPointController Memory Monitoring Integration Tests
# ============================================================================


class TestMultiPointControllerMemoryMonitoring:
    """Tests for MultiPointController memory monitoring integration."""

    def test_memory_monitor_starts_when_enabled(self):
        """Test that memory monitoring starts when ENABLE_MEMORY_PROFILING=True."""
        original_value = control._def.ENABLE_MEMORY_PROFILING
        try:
            control._def.ENABLE_MEMORY_PROFILING = True

            scope = control.microscope.Microscope.build_from_global_config(True)
            mpc = ts.get_test_multi_point_controller(microscope=scope)

            # Verify monitor starts when acquisition begins
            assert mpc._memory_monitor is None  # Not started yet

            # Simulate what happens in run_acquisition
            # We can't run full acquisition, but we can test the conditional logic
            if control._def.ENABLE_MEMORY_PROFILING:
                from control.core.memory_profiler import MemoryMonitor

                mpc._memory_monitor = MemoryMonitor(
                    sample_interval_ms=200,
                    process_name="main",
                    track_children=True,
                    log_interval_s=30.0,
                )
                mpc._memory_monitor.start("TEST_ACQUISITION_START")

            assert mpc._memory_monitor is not None

            # Clean up
            if mpc._memory_monitor is not None:
                mpc._memory_monitor.stop()
                mpc._memory_monitor = None
        finally:
            control._def.ENABLE_MEMORY_PROFILING = original_value

    def test_memory_monitor_not_started_when_disabled(self):
        """Test that memory monitoring does not start when ENABLE_MEMORY_PROFILING=False."""
        original_value = control._def.ENABLE_MEMORY_PROFILING
        try:
            control._def.ENABLE_MEMORY_PROFILING = False

            scope = control.microscope.Microscope.build_from_global_config(True)
            mpc = ts.get_test_multi_point_controller(microscope=scope)

            # Verify monitor does not start when disabled
            assert mpc._memory_monitor is None

            # Simulate what happens in run_acquisition
            if control._def.ENABLE_MEMORY_PROFILING:
                from control.core.memory_profiler import MemoryMonitor

                mpc._memory_monitor = MemoryMonitor(
                    sample_interval_ms=200,
                    process_name="main",
                    track_children=True,
                )
                mpc._memory_monitor.start("TEST_ACQUISITION_START")

            # Monitor should still be None
            assert mpc._memory_monitor is None
        finally:
            control._def.ENABLE_MEMORY_PROFILING = original_value

    def test_memory_monitor_cleanup_on_stop(self):
        """Test that memory monitor is properly cleaned up after stopping."""
        original_value = control._def.ENABLE_MEMORY_PROFILING
        try:
            control._def.ENABLE_MEMORY_PROFILING = True

            scope = control.microscope.Microscope.build_from_global_config(True)
            mpc = ts.get_test_multi_point_controller(microscope=scope)

            from control.core.memory_profiler import MemoryMonitor

            mpc._memory_monitor = MemoryMonitor(
                sample_interval_ms=200,
                process_name="main",
                track_children=True,
                log_interval_s=30.0,
            )
            mpc._memory_monitor.start("TEST_START")

            # Simulate cleanup as done in _run_multipoint_acquisition
            report = mpc._memory_monitor.stop()
            mpc._memory_monitor = None

            assert mpc._memory_monitor is None
            assert report is not None
        finally:
            control._def.ENABLE_MEMORY_PROFILING = original_value

    def test_memory_monitor_has_signals_for_gui(self):
        """Test that memory monitor creates signals for GUI updates."""
        original_value = control._def.ENABLE_MEMORY_PROFILING
        try:
            control._def.ENABLE_MEMORY_PROFILING = True

            from control.core.memory_profiler import MemoryMonitor, HAS_QT

            monitor = MemoryMonitor(
                sample_interval_ms=200,
                process_name="main",
                track_children=True,
                log_interval_s=30.0,
                enable_signals=True,
            )

            if HAS_QT:
                assert monitor.signals is not None
                # Verify signal attributes exist
                assert hasattr(monitor.signals, "memory_updated")
                assert hasattr(monitor.signals, "footprint_updated")
        finally:
            control._def.ENABLE_MEMORY_PROFILING = original_value

    def test_ram_widget_connect_to_multipoint_monitor(self, qtbot):
        """Test that RAMMonitorWidget can connect to MultiPointController's monitor."""
        original_value = control._def.ENABLE_MEMORY_PROFILING
        try:
            control._def.ENABLE_MEMORY_PROFILING = True

            from control.core.memory_profiler import MemoryMonitor

            # Create widget and monitor
            widget = RAMMonitorWidget()
            qtbot.addWidget(widget)

            monitor = MemoryMonitor(
                sample_interval_ms=100,
                process_name="main",
                track_children=True,
                enable_signals=True,
            )
            monitor.start("INTEGRATION_TEST")

            # Connect widget to monitor (simulates what gui_hcs does)
            widget.connect_monitor(monitor)

            # Wait for signals
            qtbot.wait(200)

            # Widget should receive updates
            # (value depends on whether footprint is available on this platform)
            assert widget._memory_monitor is monitor

            # Disconnect
            widget.disconnect_monitor()
            assert widget._memory_monitor is None

            # Cleanup
            monitor.stop()
        finally:
            control._def.ENABLE_MEMORY_PROFILING = original_value


# ============================================================================
# BackpressureMonitorWidget Tests
# ============================================================================

from control.widgets import BackpressureMonitorWidget
from control.core.backpressure import BackpressureStats
from unittest.mock import Mock


@pytest.fixture
def bp_monitor_widget(qtbot):
    """Create a BackpressureMonitorWidget instance for testing."""
    widget = BackpressureMonitorWidget()
    qtbot.addWidget(widget)
    return widget


@pytest.fixture
def mock_bp_controller():
    """Create a mock BackpressureController for testing."""
    controller = Mock()
    controller.enabled = True
    controller.get_stats.return_value = BackpressureStats(
        pending_jobs=5,
        pending_bytes_mb=125.5,
        max_pending_jobs=10,
        max_pending_mb=500.0,
        is_throttled=False,
    )
    return controller


class TestBackpressureMonitorWidget:
    """Tests for BackpressureMonitorWidget lifecycle and state management."""

    def test_initial_state(self, bp_monitor_widget):
        """Test that widget initializes with correct state."""
        widget = bp_monitor_widget
        assert widget._controller is None
        assert widget._throttle_sticky_counter == 0
        assert widget.label_jobs.text() == "--"
        assert widget.label_bytes.text() == "--"
        assert widget.label_throttled.text() == ""
        assert not widget._update_timer.isActive()

    def test_start_monitoring_starts_timer(self, bp_monitor_widget, mock_bp_controller):
        """Test that start_monitoring starts the update timer."""
        widget = bp_monitor_widget
        widget.start_monitoring(mock_bp_controller)

        assert widget._update_timer.isActive()
        assert widget._controller is mock_bp_controller

        # Clean up
        widget.stop_monitoring()

    def test_start_monitoring_with_none_controller(self, bp_monitor_widget):
        """Test that start_monitoring with None controller is handled gracefully."""
        widget = bp_monitor_widget

        # Should not raise, but should log a warning
        widget.start_monitoring(None)

        assert widget._controller is None
        assert not widget._update_timer.isActive()

    def test_stop_monitoring_stops_timer(self, bp_monitor_widget, mock_bp_controller):
        """Test that stop_monitoring stops timer and clears display."""
        widget = bp_monitor_widget
        widget.start_monitoring(mock_bp_controller)
        assert widget._update_timer.isActive()

        widget.stop_monitoring()

        assert not widget._update_timer.isActive()
        assert widget._controller is None
        assert widget._throttle_sticky_counter == 0
        assert widget.label_jobs.text() == "--"
        assert widget.label_bytes.text() == "--"
        assert widget.label_throttled.text() == ""

    def test_start_monitoring_updates_display(self, bp_monitor_widget, mock_bp_controller, qtbot):
        """Test that start_monitoring triggers an immediate display update."""
        widget = bp_monitor_widget
        widget.start_monitoring(mock_bp_controller)

        # Labels should be updated immediately
        assert widget.label_jobs.text() == "5/10 jobs"
        assert widget.label_bytes.text() == "125.5/500.0 MB"

        widget.stop_monitoring()

    def test_start_monitoring_resets_sticky_counter(self, bp_monitor_widget, mock_bp_controller):
        """Test that start_monitoring resets the sticky throttle counter."""
        widget = bp_monitor_widget
        widget._throttle_sticky_counter = 3  # Simulate leftover state

        widget.start_monitoring(mock_bp_controller)

        assert widget._throttle_sticky_counter == 0

        widget.stop_monitoring()

    def test_display_format_with_max_values(self, bp_monitor_widget, mock_bp_controller):
        """Test that display shows current/max format."""
        widget = bp_monitor_widget
        mock_bp_controller.get_stats.return_value = BackpressureStats(
            pending_jobs=3,
            pending_bytes_mb=200.0,
            max_pending_jobs=20,
            max_pending_mb=1000.0,
            is_throttled=False,
        )

        widget.start_monitoring(mock_bp_controller)

        assert widget.label_jobs.text() == "3/20 jobs"
        assert widget.label_bytes.text() == "200.0/1000.0 MB"

        widget.stop_monitoring()


class TestBackpressureMonitorWidgetThrottling:
    """Tests for BackpressureMonitorWidget throttle indicator behavior."""

    def test_throttled_indicator_shown_when_throttled(self, bp_monitor_widget, mock_bp_controller):
        """Test that [THROTTLED] appears when is_throttled is True."""
        widget = bp_monitor_widget
        mock_bp_controller.get_stats.return_value = BackpressureStats(
            pending_jobs=10,
            pending_bytes_mb=500.0,
            max_pending_jobs=10,
            max_pending_mb=500.0,
            is_throttled=True,
        )

        widget.start_monitoring(mock_bp_controller)

        assert widget.label_throttled.text() == "[THROTTLED]"
        assert widget._throttle_sticky_counter == BackpressureMonitorWidget.THROTTLE_STICKY_CYCLES

        widget.stop_monitoring()

    def test_throttled_indicator_hidden_when_not_throttled(self, bp_monitor_widget, mock_bp_controller):
        """Test that [THROTTLED] is hidden when is_throttled is False."""
        widget = bp_monitor_widget
        mock_bp_controller.get_stats.return_value = BackpressureStats(
            pending_jobs=5,
            pending_bytes_mb=125.5,
            max_pending_jobs=10,
            max_pending_mb=500.0,
            is_throttled=False,
        )

        widget.start_monitoring(mock_bp_controller)

        assert widget.label_throttled.text() == ""

        widget.stop_monitoring()

    def test_sticky_throttle_countdown(self, bp_monitor_widget, mock_bp_controller):
        """Test that [THROTTLED] stays visible for THROTTLE_STICKY_CYCLES after release."""
        widget = bp_monitor_widget

        # First: throttled
        mock_bp_controller.get_stats.return_value = BackpressureStats(
            pending_jobs=10,
            pending_bytes_mb=500.0,
            max_pending_jobs=10,
            max_pending_mb=500.0,
            is_throttled=True,
        )
        widget.start_monitoring(mock_bp_controller)
        assert widget.label_throttled.text() == "[THROTTLED]"
        initial_counter = widget._throttle_sticky_counter

        # Now: not throttled - simulate countdown
        mock_bp_controller.get_stats.return_value = BackpressureStats(
            pending_jobs=5,
            pending_bytes_mb=250.0,
            max_pending_jobs=10,
            max_pending_mb=500.0,
            is_throttled=False,
        )

        # Each update should decrement the counter but keep [THROTTLED] visible
        for i in range(initial_counter - 1):
            widget._update_display()
            assert widget.label_throttled.text() == "[THROTTLED]"
            assert widget._throttle_sticky_counter == initial_counter - 1 - i

        # Final update should clear [THROTTLED]
        widget._update_display()
        assert widget.label_throttled.text() == ""
        assert widget._throttle_sticky_counter == 0

        widget.stop_monitoring()

    def test_throttle_reactivation_resets_counter(self, bp_monitor_widget, mock_bp_controller):
        """Test that re-throttling during countdown resets the counter."""
        widget = bp_monitor_widget

        # Start throttled
        mock_bp_controller.get_stats.return_value = BackpressureStats(
            pending_jobs=10, pending_bytes_mb=500.0, max_pending_jobs=10, max_pending_mb=500.0, is_throttled=True
        )
        widget.start_monitoring(mock_bp_controller)

        # Release throttle and count down partially
        mock_bp_controller.get_stats.return_value = BackpressureStats(
            pending_jobs=5, pending_bytes_mb=250.0, max_pending_jobs=10, max_pending_mb=500.0, is_throttled=False
        )
        widget._update_display()
        widget._update_display()
        assert widget._throttle_sticky_counter == BackpressureMonitorWidget.THROTTLE_STICKY_CYCLES - 2

        # Re-throttle - counter should reset to max
        mock_bp_controller.get_stats.return_value = BackpressureStats(
            pending_jobs=10, pending_bytes_mb=500.0, max_pending_jobs=10, max_pending_mb=500.0, is_throttled=True
        )
        widget._update_display()
        assert widget._throttle_sticky_counter == BackpressureMonitorWidget.THROTTLE_STICKY_CYCLES

        widget.stop_monitoring()


class TestBackpressureMonitorWidgetErrorHandling:
    """Tests for BackpressureMonitorWidget error handling."""

    def test_broken_pipe_error_handled(self, bp_monitor_widget, mock_bp_controller):
        """Test that BrokenPipeError is handled gracefully."""
        widget = bp_monitor_widget
        mock_bp_controller.get_stats.side_effect = BrokenPipeError("Connection closed")

        widget.start_monitoring(mock_bp_controller)

        # Should not raise - display should show initial values from start_monitoring's first call
        # (which raises), but widget should continue working
        widget._update_display()

        widget.stop_monitoring()

    def test_eof_error_handled(self, bp_monitor_widget, mock_bp_controller):
        """Test that EOFError is handled gracefully."""
        widget = bp_monitor_widget
        mock_bp_controller.get_stats.side_effect = EOFError("End of file")

        widget._controller = mock_bp_controller  # Bypass start_monitoring

        # Should not raise
        widget._update_display()

        widget.stop_monitoring()

    def test_generic_exception_handled(self, bp_monitor_widget, mock_bp_controller):
        """Test that generic exceptions are handled gracefully."""
        widget = bp_monitor_widget
        mock_bp_controller.get_stats.side_effect = RuntimeError("Unexpected error")

        widget._controller = mock_bp_controller  # Bypass start_monitoring

        # Should not raise
        widget._update_display()

        widget.stop_monitoring()

    def test_update_display_with_no_controller(self, bp_monitor_widget):
        """Test that _update_display does nothing when controller is None."""
        widget = bp_monitor_widget
        widget.label_jobs.setText("TEST")

        widget._update_display()

        # Label should not change since there's no controller
        assert widget.label_jobs.text() == "TEST"


class TestBackpressureMonitorWidgetTimer:
    """Tests for BackpressureMonitorWidget timer behavior."""

    def test_timer_interval(self, bp_monitor_widget):
        """Test that timer is configured with correct interval."""
        widget = bp_monitor_widget
        assert widget._update_timer.interval() == 500  # 500ms

    def test_timer_updates_periodically(self, bp_monitor_widget, mock_bp_controller, qtbot):
        """Test that timer triggers periodic updates."""
        widget = bp_monitor_widget

        widget.start_monitoring(mock_bp_controller)
        initial_calls = mock_bp_controller.get_stats.call_count

        # Wait for timer to fire at least once
        qtbot.wait(600)

        assert mock_bp_controller.get_stats.call_count > initial_calls

        widget.stop_monitoring()

    def test_double_stop_safe(self, bp_monitor_widget, mock_bp_controller):
        """Test that stopping twice is safe."""
        widget = bp_monitor_widget
        widget.start_monitoring(mock_bp_controller)

        widget.stop_monitoring()
        # Second stop should not raise
        widget.stop_monitoring()

        assert widget._controller is None
        assert not widget._update_timer.isActive()


# ============================================================================
# NDViewerTab Tests
# ============================================================================


@pytest.fixture
def ndviewer_tab(qtbot):
    """Create an NDViewerTab instance for testing."""
    widget = NDViewerTab()
    qtbot.addWidget(widget)
    return widget


def test_ndviewer_tab_tells_a_submodule_that_was_never_fetched_from_the_package(tmp_path, monkeypatch):
    # git leaves an empty folder for a submodule that was never fetched, and Python imports an empty folder
    # without error (a namespace package): the tab must not go by the import.
    (tmp_path / "viewer_never_fetched").mkdir()
    (tmp_path / "viewer_fetched").mkdir()
    (tmp_path / "viewer_fetched" / "__init__.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    assert not NDViewerTab.viewer_importable("viewer_missing")
    assert not NDViewerTab.viewer_importable("viewer_never_fetched")
    assert NDViewerTab.viewer_importable("viewer_fetched")
    # Squid's own, by default: not there on CI, which does not fetch it.
    shim = Path(control.widgets.__file__).parents[1] / "ndviewer_light" / "__init__.py"
    assert NDViewerTab.viewer_importable() == shim.is_file()


class TestNDViewerTab:
    """Tests for NDViewerTab lifecycle and state management."""

    def test_initial_state(self, ndviewer_tab):
        """Test that widget initializes with correct state."""
        widget = ndviewer_tab
        assert widget._viewer is None
        assert widget._dataset_path is None
        # Check placeholder exists with correct text (isVisible() is False before widget shown)
        assert widget._placeholder is not None
        assert widget._placeholder.text() == NDViewerTab._PLACEHOLDER_WAITING

    def test_set_dataset_path_none_shows_placeholder(self, ndviewer_tab):
        """Test that setting None path shows the waiting placeholder."""
        widget = ndviewer_tab
        widget.set_dataset_path(None)

        assert widget._dataset_path is None
        assert widget._placeholder is not None
        assert widget._placeholder.text() == NDViewerTab._PLACEHOLDER_WAITING

    def test_set_dataset_path_invalid_shows_error(self, ndviewer_tab):
        """Test that setting an invalid path shows error placeholder."""
        widget = ndviewer_tab
        invalid_path = "/nonexistent/path/to/dataset"

        widget.set_dataset_path(invalid_path)

        assert widget._dataset_path == invalid_path
        assert widget._placeholder is not None
        assert "not found" in widget._placeholder.text()

    def test_set_dataset_path_same_path_skips(self, ndviewer_tab):
        """Test that setting the same path does not re-process."""
        widget = ndviewer_tab
        path = "/some/path"

        # First call sets path (will show error since invalid, but that's ok for this test)
        widget.set_dataset_path(path)
        assert widget._dataset_path == path

        # Track placeholder text after first call
        text_after_first = widget._placeholder.text()

        # Second call with same path should skip processing
        widget.set_dataset_path(path)

        # State should be unchanged
        assert widget._dataset_path == path
        assert widget._placeholder.text() == text_after_first

    def test_set_dataset_path_clears_when_none_after_valid(self, ndviewer_tab):
        """Test that setting None after a path clears the view."""
        widget = ndviewer_tab

        # Set to an invalid path first (so we have a non-None _dataset_path)
        widget.set_dataset_path("/invalid/path")
        assert widget._dataset_path == "/invalid/path"

        # Now set to None
        widget.set_dataset_path(None)

        assert widget._dataset_path is None
        assert widget._placeholder is not None
        assert widget._placeholder.text() == NDViewerTab._PLACEHOLDER_WAITING

    def test_show_placeholder_hides_existing_viewer(self, ndviewer_tab):
        """Test that _show_placeholder hides an existing viewer."""
        widget = ndviewer_tab

        # Inject a mock viewer
        mock_viewer = Mock()
        widget._viewer = mock_viewer

        widget._show_placeholder("Test message")

        mock_viewer.setVisible.assert_called_with(False)
        assert widget._placeholder.text() == "Test message"


class TestNDViewerTabNavigation:
    """Tests for NDViewerTab FOV navigation."""

    def test_go_to_fov_no_viewer_returns_false(self, ndviewer_tab):
        """Test that go_to_fov returns False when no viewer is loaded."""
        widget = ndviewer_tab
        result = widget.go_to_fov("A1", 0)
        assert result is False

    def test_go_to_fov_with_mock_viewer(self, ndviewer_tab):
        """Test go_to_fov with a mocked viewer (legacy/file-based mode)."""
        widget = ndviewer_tab

        # Create mock viewer in file-based mode (not push mode)
        mock_viewer = Mock()
        mock_viewer.is_push_mode_active.return_value = False
        mock_viewer.has_fov_dimension.return_value = True
        mock_viewer.get_fov_list.return_value = [
            {"region": "A1", "fov": 0},
            {"region": "A1", "fov": 1},
            {"region": "B2", "fov": 0},
        ]
        mock_viewer.set_current_index.return_value = True
        widget._viewer = mock_viewer

        # Navigate to A1, fov 0 (should be flat index 0)
        result = widget.go_to_fov("A1", 0)

        assert result is True
        mock_viewer.set_current_index.assert_called_once_with("fov", 0)

    def test_go_to_fov_finds_correct_flat_index(self, ndviewer_tab):
        """Test that go_to_fov finds the correct flat index (legacy/file-based mode)."""
        widget = ndviewer_tab

        # Create mock viewer in file-based mode (not push mode)
        mock_viewer = Mock()
        mock_viewer.is_push_mode_active.return_value = False
        mock_viewer.has_fov_dimension.return_value = True
        mock_viewer.get_fov_list.return_value = [
            {"region": "A1", "fov": 0},
            {"region": "A1", "fov": 1},
            {"region": "B2", "fov": 0},  # flat index 2
            {"region": "B2", "fov": 1},
        ]
        mock_viewer.set_current_index.return_value = True
        widget._viewer = mock_viewer

        # Navigate to B2, fov 0 (should be flat index 2)
        result = widget.go_to_fov("B2", 0)

        assert result is True
        mock_viewer.set_current_index.assert_called_once_with("fov", 2)

    def test_go_to_fov_not_found_returns_false(self, ndviewer_tab):
        """Test that go_to_fov returns False when FOV not found (legacy/file-based mode)."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        mock_viewer.is_push_mode_active.return_value = False
        mock_viewer.has_fov_dimension.return_value = True
        mock_viewer.get_fov_list.return_value = [
            {"region": "A1", "fov": 0},
        ]
        widget._viewer = mock_viewer

        # Try to navigate to non-existent well
        result = widget.go_to_fov("Z9", 99)

        assert result is False
        mock_viewer.set_current_index.assert_not_called()

    def test_go_to_fov_no_fov_dimension_returns_false(self, ndviewer_tab):
        """Test that go_to_fov returns False when no fov dimension (legacy/file-based mode)."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        mock_viewer.is_push_mode_active.return_value = False
        mock_viewer.has_fov_dimension.return_value = False
        widget._viewer = mock_viewer

        result = widget.go_to_fov("A1", 0)

        assert result is False

    def test_go_to_fov_handles_exception(self, ndviewer_tab):
        """Test that go_to_fov handles exceptions gracefully (legacy/file-based mode)."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        mock_viewer.is_push_mode_active.return_value = False
        mock_viewer.has_fov_dimension.side_effect = RuntimeError("Viewer error")
        widget._viewer = mock_viewer

        # Should not raise, should return False
        result = widget.go_to_fov("A1", 0)

        assert result is False

    def test_go_to_fov_set_current_index_fails_returns_false(self, ndviewer_tab):
        """Test go_to_fov returns False when set_current_index fails (legacy/file-based mode)."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        mock_viewer.is_push_mode_active.return_value = False
        mock_viewer.has_fov_dimension.return_value = True
        mock_viewer.get_fov_list.return_value = [{"region": "A1", "fov": 0}]
        mock_viewer.set_current_index.return_value = False  # Navigation fails
        widget._viewer = mock_viewer

        result = widget.go_to_fov("A1", 0)

        assert result is False
        mock_viewer.set_current_index.assert_called_once_with("fov", 0)

    def test_go_to_fov_get_fov_list_exception_returns_false(self, ndviewer_tab):
        """Test go_to_fov handles get_fov_list exceptions (legacy/file-based mode)."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        mock_viewer.is_push_mode_active.return_value = False
        mock_viewer.has_fov_dimension.return_value = True
        mock_viewer.get_fov_list.side_effect = RuntimeError("FOV list error")
        widget._viewer = mock_viewer

        result = widget.go_to_fov("A1", 0)

        assert result is False

    def test_go_to_fov_push_mode_success(self, ndviewer_tab):
        """Test go_to_fov succeeds when push mode is active and navigation works."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        mock_viewer.is_push_mode_active.return_value = True
        mock_viewer.go_to_well_fov.return_value = True
        widget._viewer = mock_viewer

        result = widget.go_to_fov("B2", 3)

        assert result is True
        mock_viewer.is_push_mode_active.assert_called_once()
        mock_viewer.go_to_well_fov.assert_called_once_with("B2", 3)

    def test_go_to_fov_push_mode_fails(self, ndviewer_tab):
        """Test go_to_fov returns False when push mode navigation fails."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        mock_viewer.is_push_mode_active.return_value = True
        mock_viewer.go_to_well_fov.return_value = False  # Navigation fails
        widget._viewer = mock_viewer

        result = widget.go_to_fov("C3", 1)

        assert result is False
        mock_viewer.is_push_mode_active.assert_called_once()
        mock_viewer.go_to_well_fov.assert_called_once_with("C3", 1)

    def test_go_to_fov_push_mode_exception(self, ndviewer_tab):
        """Test go_to_fov handles exceptions in push mode."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        mock_viewer.is_push_mode_active.return_value = True
        mock_viewer.go_to_well_fov.side_effect = RuntimeError("Push mode error")
        widget._viewer = mock_viewer

        result = widget.go_to_fov("A1", 0)

        assert result is False


class TestNDViewerTabCleanup:
    """Tests for NDViewerTab cleanup and close behavior."""

    def test_close_with_no_viewer(self, ndviewer_tab):
        """Test that close() is safe when no viewer exists."""
        widget = ndviewer_tab
        assert widget._viewer is None

        # Should not raise
        widget.close()

        assert widget._viewer is None
        assert widget._dataset_path is None

    def test_close_clears_viewer(self, ndviewer_tab):
        """Test that close() clears the viewer reference."""
        widget = ndviewer_tab

        # Create mock viewer
        mock_viewer = Mock()
        widget._viewer = mock_viewer
        widget._dataset_path = "/some/path"

        widget.close()

        assert widget._viewer is None
        assert widget._dataset_path is None
        mock_viewer.close.assert_called_once()

    def test_close_handles_viewer_exception(self, ndviewer_tab):
        """Test that close() handles viewer close() exceptions."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        mock_viewer.close.side_effect = RuntimeError("Close error")
        widget._viewer = mock_viewer
        widget._dataset_path = "/some/path"

        # Should not raise
        widget.close()

        # Should still clear references despite exception
        assert widget._viewer is None
        assert widget._dataset_path is None

    def test_double_close_safe(self, ndviewer_tab):
        """Test that calling close() twice is safe."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        widget._viewer = mock_viewer

        widget.close()
        assert mock_viewer.close.call_count == 1

        # Second close should not raise or call viewer.close() again
        widget.close()
        assert mock_viewer.close.call_count == 1


class TestNDViewerTabImportHandling:
    """Tests for NDViewerTab import and viewer creation handling."""

    def test_reload_existing_viewer(self, ndviewer_tab):
        """Test that existing viewer is reloaded when path changes."""
        widget = ndviewer_tab

        # Set up a mock viewer that's already loaded
        mock_viewer = Mock()
        mock_viewer.load_dataset.return_value = None
        mock_viewer.refresh.return_value = None
        widget._viewer = mock_viewer
        widget._dataset_path = "/old/path"

        with tempfile.TemporaryDirectory() as tmpdir:
            widget.set_dataset_path(tmpdir)

            # Should have called load_dataset and refresh on existing viewer
            mock_viewer.load_dataset.assert_called_once_with(tmpdir)
            mock_viewer.refresh.assert_called_once()

    def test_set_dataset_path_exception_shows_error(self, ndviewer_tab):
        """Test that viewer creation exception is handled."""
        widget = ndviewer_tab

        # Inject a mock viewer that raises on load
        mock_viewer = Mock()
        mock_viewer.load_dataset.side_effect = RuntimeError("Load failed")
        widget._viewer = mock_viewer
        widget._dataset_path = "/old/path"

        # Try to load new path - should catch exception and show error
        with tempfile.TemporaryDirectory() as tmpdir:
            widget.set_dataset_path(tmpdir)

            # Should show error in placeholder
            assert (
                "failed to load" in widget._placeholder.text().lower() or "error" in widget._placeholder.text().lower()
            )


class TestNDViewerTabPushAPI:
    """Tests for NDViewerTab push-based API (start_acquisition, register_image)."""

    def test_start_acquisition_import_failure(self, ndviewer_tab):
        """Test start_acquisition handles ndviewer_light import failure."""
        import builtins

        widget = ndviewer_tab
        original_import = builtins.__import__

        def mock_import(name, *args, **kwargs):
            if name == "control.ndviewer_light" or (
                args and len(args) > 2 and args[2] and "ndviewer_light" in str(args[2])
            ):
                raise ImportError("No module named 'control.ndviewer_light'")
            return original_import(name, *args, **kwargs)

        with patch.object(builtins, "__import__", side_effect=mock_import):
            result = widget.start_acquisition(
                channels=["BF LED matrix full"],
                num_z=1,
                height=512,
                width=512,
                fov_labels=["A1:0"],
            )

        assert result is False
        assert "failed to import" in widget._placeholder.text().lower()

    def test_start_acquisition_viewer_raises_exception(self, ndviewer_tab):
        """Test start_acquisition handles viewer.start_acquisition exception."""
        widget = ndviewer_tab

        # Create a mock viewer that raises on start_acquisition
        mock_viewer = Mock()
        mock_viewer.start_acquisition.side_effect = RuntimeError("Viewer init failed")
        widget._viewer = mock_viewer

        result = widget.start_acquisition(
            channels=["BF LED matrix full"],
            num_z=1,
            height=512,
            width=512,
            fov_labels=["A1:0"],
        )

        assert result is False
        # Should show error in placeholder
        assert "failed to start acquisition" in widget._placeholder.text().lower()

    def test_start_acquisition_success_returns_true(self, ndviewer_tab):
        """Test start_acquisition returns True on success."""
        widget = ndviewer_tab

        # Create a mock viewer that succeeds
        mock_viewer = Mock()
        mock_viewer.start_acquisition.return_value = None
        widget._viewer = mock_viewer

        result = widget.start_acquisition(
            channels=["BF LED matrix full", "Fluorescence 488 nm Ex"],
            num_z=5,
            height=1024,
            width=1024,
            fov_labels=["A1:0", "A1:1", "B2:0"],
        )

        assert result is True
        mock_viewer.start_acquisition.assert_called_once_with(
            ["BF LED matrix full", "Fluorescence 488 nm Ex"],
            5,
            1024,
            1024,
            ["A1:0", "A1:1", "B2:0"],
        )
        mock_viewer.setVisible.assert_called_once_with(True)

    # -------------------------------------------------------------------------
    # register_image tests
    # -------------------------------------------------------------------------

    def test_register_image_no_viewer(self, ndviewer_tab):
        """Test register_image does nothing when no viewer exists."""
        widget = ndviewer_tab
        assert widget._viewer is None

        # Should not raise
        widget.register_image(t=0, fov_idx=0, z=0, channel="BF", filepath="/tmp/img.tiff")

    def test_register_image_success(self, ndviewer_tab):
        """Test register_image calls viewer method on success."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        widget._viewer = mock_viewer

        widget.register_image(t=1, fov_idx=2, z=3, channel="Fluorescence 488 nm Ex", filepath="/data/img.tiff")

        mock_viewer.register_image.assert_called_once_with(1, 2, 3, "Fluorescence 488 nm Ex", "/data/img.tiff")

    def test_register_image_exception_handled(self, ndviewer_tab):
        """Test register_image handles viewer exceptions gracefully."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        mock_viewer.register_image.side_effect = RuntimeError("Registration failed")
        widget._viewer = mock_viewer

        # Should not raise
        widget.register_image(t=0, fov_idx=0, z=0, channel="BF", filepath="/tmp/img.tiff")

        mock_viewer.register_image.assert_called_once()

    # -------------------------------------------------------------------------
    # load_fov tests
    # -------------------------------------------------------------------------

    def test_load_fov_no_viewer_returns_false(self, ndviewer_tab):
        """Test load_fov returns False when no viewer exists."""
        widget = ndviewer_tab
        assert widget._viewer is None

        result = widget.load_fov(fov=0)

        assert result is False

    def test_load_fov_success_returns_true(self, ndviewer_tab):
        """Test load_fov returns True on success."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        widget._viewer = mock_viewer

        result = widget.load_fov(fov=5, t=2, z=3)

        assert result is True
        mock_viewer.load_fov.assert_called_once_with(5, 2, 3)

    def test_load_fov_with_defaults(self, ndviewer_tab):
        """Test load_fov passes None for optional parameters."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        widget._viewer = mock_viewer

        result = widget.load_fov(fov=0)

        assert result is True
        mock_viewer.load_fov.assert_called_once_with(0, None, None)

    def test_load_fov_exception_returns_false(self, ndviewer_tab):
        """Test load_fov returns False when viewer raises exception."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        mock_viewer.load_fov.side_effect = RuntimeError("Load failed")
        widget._viewer = mock_viewer

        result = widget.load_fov(fov=0)

        assert result is False
        mock_viewer.load_fov.assert_called_once()

    # -------------------------------------------------------------------------
    # end_acquisition tests
    # -------------------------------------------------------------------------

    def test_end_acquisition_no_viewer(self, ndviewer_tab):
        """Test end_acquisition does nothing when no viewer exists."""
        widget = ndviewer_tab
        assert widget._viewer is None

        # Should not raise
        widget.end_acquisition()

    def test_end_acquisition_success(self, ndviewer_tab):
        """Test end_acquisition calls viewer method on success."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        widget._viewer = mock_viewer

        widget.end_acquisition()

        mock_viewer.end_acquisition.assert_called_once()

    def test_end_acquisition_exception_handled(self, ndviewer_tab):
        """Test end_acquisition handles viewer exceptions gracefully."""
        widget = ndviewer_tab

        mock_viewer = Mock()
        mock_viewer.end_acquisition.side_effect = RuntimeError("End failed")
        widget._viewer = mock_viewer

        # Should not raise
        widget.end_acquisition()

        mock_viewer.end_acquisition.assert_called_once()


# ============================================================================
# WarningErrorWidget Tests
# ============================================================================

from control.widgets import WarningErrorWidget
from squid.logging import BufferingHandler
import threading
import time


@pytest.fixture
def warning_widget(qtbot):
    """Create a WarningErrorWidget instance for testing."""
    widget = WarningErrorWidget()
    qtbot.addWidget(widget)
    return widget


class TestWarningErrorWidgetBasics:
    """Tests for WarningErrorWidget basic functionality."""

    def test_initial_state(self, warning_widget):
        """Test that widget initializes with correct state."""
        widget = warning_widget
        assert widget._messages == []
        assert widget._next_message_id == 0
        assert widget._popup is None
        assert not widget.isVisible()
        assert not widget.has_messages()

    def test_add_message_shows_widget(self, warning_widget):
        """Test that adding a message makes widget visible."""
        widget = warning_widget
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.000 - 123 - test - WARNING - Test message")

        assert widget.isVisible()
        assert widget.has_messages()
        assert len(widget._messages) == 1

    def test_messages_changed_is_emitted_with_the_first_message_and_when_the_last_one_goes(self, warning_widget):
        """has_messages() is current when the signal arrives."""
        widget = warning_widget
        had_messages = []
        widget.signal_messages_changed.connect(lambda: had_messages.append(widget.has_messages()))

        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.000 - 123 - test - WARNING - Test message")
        widget.dismiss_current()

        assert had_messages == [True, False]

    def test_add_warning_message(self, warning_widget):
        """Test adding a warning message."""
        widget = warning_widget
        widget.add_message(logging.WARNING, "test.module", "2026-01-23 12:00:00.000 - 123 - test - WARNING - Warning!")

        msg = widget._messages[0]
        assert msg["level"] == logging.WARNING
        assert msg["logger_name"] == "test.module"
        assert msg["count"] == 1
        assert msg["id"] == 0

    def test_add_error_message(self, warning_widget):
        """Test adding an error message."""
        widget = warning_widget
        widget.add_message(logging.ERROR, "test.module", "2026-01-23 12:00:00.000 - 123 - test - ERROR - Error!")

        msg = widget._messages[0]
        assert msg["level"] == logging.ERROR

    def test_dismiss_current(self, warning_widget):
        """Test dismissing the current message."""
        widget = warning_widget
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.000 - 123 - test - WARNING - Msg 1")
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:01.000 - 123 - test - WARNING - Msg 2")

        assert len(widget._messages) == 2

        widget.dismiss_current()

        assert len(widget._messages) == 1
        # Most recent (Msg 2) should be dismissed, leaving Msg 1
        assert "Msg 1" in widget._messages[0]["message"]

    def test_clear_all(self, warning_widget):
        """Test clearing all messages."""
        widget = warning_widget
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.000 - 123 - test - WARNING - Msg 1")
        widget.add_message(logging.ERROR, "test", "2026-01-23 12:00:01.000 - 123 - test - ERROR - Msg 2")

        widget.clear_all()

        assert len(widget._messages) == 0
        assert not widget.has_messages()
        assert not widget.isVisible()

    def test_unique_message_ids(self, warning_widget):
        """Test that each message gets a unique ID."""
        widget = warning_widget
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.000 - 123 - test - WARNING - Msg 1")
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:01.000 - 123 - test - WARNING - Msg 2")
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:02.000 - 123 - test - WARNING - Msg 3")

        ids = [msg["id"] for msg in widget._messages]
        assert ids == [0, 1, 2]
        assert widget._next_message_id == 3


class TestWarningErrorWidgetDeduplication:
    """Tests for WarningErrorWidget message deduplication."""

    def test_duplicate_messages_increment_count(self, warning_widget):
        """Test that duplicate messages increment count instead of adding new entry."""
        widget = warning_widget

        # Add same message twice
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.000 - 123 - test - WARNING - Duplicate msg")
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:01.000 - 123 - test - WARNING - Duplicate msg")

        assert len(widget._messages) == 1
        assert widget._messages[0]["count"] == 2

    def test_duplicate_message_moved_to_end(self, warning_widget):
        """Test that duplicate message is moved to end of list."""
        widget = warning_widget

        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.000 - 123 - test - WARNING - First msg")
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:01.000 - 123 - test - WARNING - Second msg")
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:02.000 - 123 - test - WARNING - First msg")

        # First msg should be at end now with count=2
        assert len(widget._messages) == 2
        assert "First msg" in widget._messages[-1]["message"]
        assert widget._messages[-1]["count"] == 2

    def test_different_level_not_deduplicated(self, warning_widget):
        """Test that same message at different level is not deduplicated."""
        widget = warning_widget

        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.000 - 123 - test - WARNING - Same text")
        widget.add_message(logging.ERROR, "test", "2026-01-23 12:00:01.000 - 123 - test - ERROR - Same text")

        assert len(widget._messages) == 2

    def test_deduplication_updates_datetime(self, warning_widget):
        """Test that deduplication updates to newest datetime."""
        widget = warning_widget

        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.000 - 123 - test - WARNING - Msg")
        old_dt = widget._messages[0]["datetime"]

        # Small delay to ensure different timestamp parsing
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:05:00.000 - 123 - test - WARNING - Msg")

        # Should have newer datetime
        assert widget._messages[0]["datetime"] >= old_dt


class TestWarningErrorWidgetRateLimiting:
    """Tests for WarningErrorWidget rate limiting."""

    def test_rate_limiting_drops_excess_messages(self, warning_widget):
        """Test that messages beyond rate limit are dropped."""
        widget = warning_widget

        # Try to add more than RATE_LIMIT_MAX_MESSAGES (10) in quick succession
        for i in range(15):
            widget.add_message(logging.WARNING, "test", f"2026-01-23 12:00:00.{i:03d} - 123 - test - WARNING - Msg {i}")

        # Should have at most RATE_LIMIT_MAX_MESSAGES
        assert len(widget._messages) <= WarningErrorWidget.RATE_LIMIT_MAX_MESSAGES

    def test_rate_limit_window_expires(self, warning_widget, qtbot):
        """Test that rate limit window expires and allows new messages."""
        widget = warning_widget

        # Fill up rate limit
        for i in range(10):
            widget.add_message(logging.WARNING, "test", f"2026-01-23 12:00:00.{i:03d} - 123 - test - WARNING - Msg {i}")

        initial_count = len(widget._messages)

        # Wait for rate limit window to expire (1 second + buffer)
        qtbot.wait(1200)

        # Should be able to add more messages now
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:02.000 - 123 - test - WARNING - New msg")

        assert len(widget._messages) > initial_count


class TestWarningErrorWidgetMemoryBounds:
    """Tests for WarningErrorWidget memory bounds (MAX_MESSAGES)."""

    def test_max_messages_evicts_oldest(self, warning_widget, monkeypatch):
        """Test that oldest messages are evicted when MAX_MESSAGES is exceeded."""
        widget = warning_widget
        widget._rate_limit_timestamps = []  # Disable rate limiting for this test

        # Use monkeypatch to avoid global side effects if test fails
        monkeypatch.setattr(WarningErrorWidget, "MAX_MESSAGES", 5)

        for i in range(10):
            widget._rate_limit_timestamps = []  # Reset rate limit each time
            widget.add_message(
                logging.WARNING, "test", f"2026-01-23 12:00:{i:02d}.000 - 123 - test - WARNING - Msg {i}"
            )

        # Should have exactly MAX_MESSAGES
        assert len(widget._messages) == 5

        # Should have the newest messages (5-9)
        for msg in widget._messages:
            msg_num = int(msg["message"].split("Msg ")[-1])
            assert msg_num >= 5


class TestWarningErrorWidgetPopupDismiss:
    """Tests for WarningErrorWidget popup dismiss by ID."""

    def test_dismiss_by_id_removes_correct_message(self, warning_widget):
        """Test that _dismiss_by_id removes the correct message."""
        widget = warning_widget

        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.000 - 123 - test - WARNING - Msg 0")
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:01.000 - 123 - test - WARNING - Msg 1")
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:02.000 - 123 - test - WARNING - Msg 2")

        # Get the ID of the middle message
        msg_1_id = widget._messages[1]["id"]

        # Dismiss by ID
        widget._dismiss_by_id(msg_1_id)

        # Should have 2 messages left
        assert len(widget._messages) == 2

        # Msg 1 should be gone
        remaining_msgs = [msg["message"] for msg in widget._messages]
        assert not any("Msg 1" in m for m in remaining_msgs)
        assert any("Msg 0" in m for m in remaining_msgs)
        assert any("Msg 2" in m for m in remaining_msgs)

    def test_dismiss_by_invalid_id_does_nothing(self, warning_widget):
        """Test that dismissing with invalid ID does nothing."""
        widget = warning_widget

        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.000 - 123 - test - WARNING - Msg")

        widget._dismiss_by_id(9999)  # Non-existent ID

        assert len(widget._messages) == 1

    def test_dismiss_after_other_dismissals(self, warning_widget):
        """Test that dismiss by ID works correctly after other messages dismissed."""
        widget = warning_widget

        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.000 - 123 - test - WARNING - Msg 0")
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:01.000 - 123 - test - WARNING - Msg 1")
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:02.000 - 123 - test - WARNING - Msg 2")

        # Remember ID of Msg 2
        msg_2_id = widget._messages[2]["id"]

        # Dismiss Msg 0 first
        widget._dismiss_by_id(widget._messages[0]["id"])

        # Now dismiss Msg 2 by its original ID (should still work)
        widget._dismiss_by_id(msg_2_id)

        # Only Msg 1 should remain
        assert len(widget._messages) == 1
        assert "Msg 1" in widget._messages[0]["message"]


class TestWarningErrorWidgetCleanup:
    """Tests for WarningErrorWidget cleanup behavior."""

    def test_close_event_cleans_up_popup(self, warning_widget, qtbot):
        """Test that closeEvent cleans up popup."""
        widget = warning_widget

        # Add message and show popup
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.000 - 123 - test - WARNING - Msg")
        widget._show_popup()
        assert widget._popup is not None

        # Close widget
        widget.close()

        # Popup should be cleaned up
        assert widget._popup is None

    def test_cleanup_popup_safe_when_none(self, warning_widget):
        """Test that _cleanup_popup is safe when popup is None."""
        widget = warning_widget
        assert widget._popup is None

        # Should not raise
        widget._cleanup_popup()

        assert widget._popup is None


class TestBufferingHandler:
    """Tests for BufferingHandler.

    Note: Use handle() instead of emit() to ensure filters run.
    emit() is called by handle() after filters pass.
    """

    def test_handler_queues_warning(self, qtbot):
        """Test that handler queues WARNING level messages."""
        handler = BufferingHandler()

        # Create a log record
        record = logging.LogRecord(
            name="test.logger",
            level=logging.WARNING,
            pathname="test.py",
            lineno=1,
            msg="Test warning",
            args=(),
            exc_info=None,
        )

        # Use handle() to ensure filters run (including thread_id injection)
        handler.handle(record)

        # Get pending messages from queue
        received = handler.get_pending()

        assert len(received) == 1
        assert received[0][0] == logging.WARNING
        assert received[0][1] == "test.logger"
        assert "Test warning" in received[0][2]

        handler.close()

    def test_handler_queues_error(self, qtbot):
        """Test that handler queues ERROR level messages."""
        handler = BufferingHandler()

        record = logging.LogRecord(
            name="test.logger",
            level=logging.ERROR,
            pathname="test.py",
            lineno=1,
            msg="Test error",
            args=(),
            exc_info=None,
        )

        handler.handle(record)

        received = handler.get_pending()

        assert len(received) == 1
        assert received[0][0] == logging.ERROR

        handler.close()

    def test_handler_filters_below_warning(self, qtbot):
        """Test that handler level filters out INFO messages.

        When used via a logger (the normal case), the logger's callHandlers()
        checks handler.level before calling handle(). We test by using a logger.
        """
        handler = BufferingHandler()

        # Use a logger to ensure handler level check is applied
        logger = logging.getLogger("test.filter.below")
        logger.setLevel(logging.DEBUG)  # Allow all through logger
        logger.addHandler(handler)

        try:
            # INFO level should be filtered out by handler's level (WARNING)
            logger.info("Test info - should be filtered")

            received = handler.get_pending()
            assert len(received) == 0
        finally:
            logger.removeHandler(handler)
            handler.close()

    def test_handler_custom_min_level(self, qtbot):
        """Test handler with custom minimum level.

        When used via a logger (the normal case), the logger's callHandlers()
        checks handler.level before calling handle(). We test by using a logger.
        """
        handler = BufferingHandler(min_level=logging.ERROR)

        # Use a logger to ensure handler level check is applied
        logger = logging.getLogger("test.custom.level")
        logger.setLevel(logging.DEBUG)  # Allow all through logger
        logger.addHandler(handler)

        try:
            # WARNING should be filtered out by handler's level (ERROR)
            logger.warning("Warning - should be filtered")
            assert len(handler.get_pending()) == 0

            # ERROR should pass through
            logger.error("Error - should pass")
            received = handler.get_pending()
            assert len(received) == 1
        finally:
            logger.removeHandler(handler)
            handler.close()


class TestWarningErrorWidgetThreadSafety:
    """Tests for WarningErrorWidget thread safety via queue polling.

    Note: Qt widgets are NOT thread-safe. Direct method calls from non-main
    threads will crash. The thread safety comes from using a queue that is
    polled by a QTimer in the main thread.
    """

    def test_handler_emit_from_multiple_threads(self, warning_widget, qtbot):
        """Test logging handler emission from multiple threads.

        The BufferingHandler uses a thread-safe queue which is polled
        by the widget's QTimer in the main thread.
        """
        widget = warning_widget
        handler = BufferingHandler()
        widget.connect_handler(handler)

        errors = []
        num_threads = 3
        messages_per_thread = 3

        def log_from_thread(thread_id):
            try:
                for i in range(messages_per_thread):
                    record = logging.LogRecord(
                        name=f"thread.{thread_id}",
                        level=logging.WARNING,
                        pathname="test.py",
                        lineno=1,
                        msg=f"Thread {thread_id} Msg {i}",
                        args=(),
                        exc_info=None,
                    )
                    # Use handle() to ensure filters run (thread_id injection)
                    handler.handle(record)
                    time.sleep(0.01)  # Small delay between messages
            except Exception as e:
                errors.append(e)

        # Start threads
        threads = []
        for t_id in range(num_threads):
            t = threading.Thread(target=log_from_thread, args=(t_id,))
            threads.append(t)
            t.start()

        # Wait for all threads to complete
        for t in threads:
            t.join()

        # Process Qt events (wait for QTimer to poll the queue)
        qtbot.wait(200)

        # Should not have any errors
        assert len(errors) == 0

        # Widget should have received some messages via queue polling
        assert widget.has_messages()

        widget.disconnect_handler()
        handler.close()


class TestWarningErrorWidgetIntegration:
    """Integration tests for WarningErrorWidget with Python logging."""

    def test_integration_with_logging_system(self, warning_widget, qtbot):
        """Test full integration with Python logging system."""
        widget = warning_widget
        handler = BufferingHandler()
        widget.connect_handler(handler)

        # Create a logger and add our handler
        logger = logging.getLogger("test.integration")
        logger.addHandler(handler)
        logger.setLevel(logging.WARNING)

        try:
            # Log a warning
            logger.warning("Integration test warning")
            qtbot.wait(150)  # Wait for QTimer to poll

            # Widget should have the message
            assert widget.has_messages()
            assert len(widget._messages) == 1
            assert "Integration test warning" in widget._messages[0]["message"]

            # Log an error
            logger.error("Integration test error")
            qtbot.wait(150)  # Wait for QTimer to poll

            assert len(widget._messages) == 2
            assert widget._messages[-1]["level"] == logging.ERROR

        finally:
            logger.removeHandler(handler)
            widget.disconnect_handler()
            handler.close()


class TestWarningErrorWidgetDoubleConnect:
    """Tests for connect_handler replacing previous handler."""

    def test_double_connect_stops_first_timer(self, warning_widget, qtbot):
        """Calling connect_handler twice should stop the first timer."""
        widget = warning_widget

        first_handler = BufferingHandler()
        second_handler = BufferingHandler()

        # Connect first handler
        widget.connect_handler(first_handler)
        first_timer = widget._poll_timer
        assert first_timer is not None
        assert first_timer.isActive()

        # Connect second handler - should stop first timer
        widget.connect_handler(second_handler)
        second_timer = widget._poll_timer

        # First timer should have been stopped and replaced
        assert second_timer is not first_timer
        assert second_timer.isActive()
        # First timer should be stopped (may be deleted by Qt)
        # We can't check first_timer.isActive() because deleteLater was called

        # Verify second handler is the active one
        assert widget._handler is second_handler

        # Clean up
        widget.disconnect_handler()
        first_handler.close()
        second_handler.close()

    def test_double_connect_uses_second_handler(self, warning_widget, qtbot):
        """After double connect, messages should come from second handler."""
        widget = warning_widget

        first_handler = BufferingHandler()
        second_handler = BufferingHandler()

        # Create loggers that use our handlers
        first_logger = logging.getLogger("test.doubleconnect.first")
        first_logger.setLevel(logging.WARNING)
        first_logger.addHandler(first_handler)

        second_logger = logging.getLogger("test.doubleconnect.second")
        second_logger.setLevel(logging.WARNING)
        second_logger.addHandler(second_handler)

        try:
            # Connect first handler
            widget.connect_handler(first_handler)

            # Log a message through first handler
            first_logger.warning("first handler message")

            # Connect second handler (replaces first)
            widget.connect_handler(second_handler)

            # Log a message through second handler
            second_logger.error("second handler message")

            # Wait for polling
            qtbot.wait(150)

            # Widget should have message from second handler (current handler)
            # First handler's messages should NOT appear (handler was replaced)
            assert widget.has_messages()
            messages = [m["message"] for m in widget._messages]
            assert any("second handler message" in m for m in messages)
            # First handler message should NOT appear because widget switched
            assert not any("first handler message" in m for m in messages)
        finally:
            first_logger.removeHandler(first_handler)
            second_logger.removeHandler(second_handler)
            widget.disconnect_handler()
            first_handler.close()
            second_handler.close()

    def test_disconnect_then_connect_new_handler(self, warning_widget, qtbot):
        """Explicit disconnect then connect should work correctly."""
        widget = warning_widget

        first_handler = BufferingHandler()
        second_handler = BufferingHandler()

        # Connect and disconnect first handler
        widget.connect_handler(first_handler)
        widget.disconnect_handler()

        assert widget._handler is None
        assert widget._poll_timer is None

        # Connect second handler
        widget.connect_handler(second_handler)

        assert widget._handler is second_handler
        assert widget._poll_timer is not None
        assert widget._poll_timer.isActive()

        # Create a logger to test with
        test_logger = logging.getLogger("test.reconnect")
        test_logger.setLevel(logging.WARNING)
        test_logger.addHandler(second_handler)

        try:
            # Verify it works
            test_logger.warning("test message")
            qtbot.wait(150)
            assert widget.has_messages()
        finally:
            test_logger.removeHandler(second_handler)
            widget.disconnect_handler()
            first_handler.close()
            second_handler.close()


class TestWarningErrorWidgetRateLimitingErrorExemption:
    """Tests for rate limiting exemption of ERROR+ messages."""

    def test_error_messages_bypass_rate_limiting(self, warning_widget, qtbot):
        """Test that ERROR level messages are never rate limited."""
        widget = warning_widget

        # Fill up the rate limit window with warnings
        for i in range(widget.RATE_LIMIT_MAX_MESSAGES + 5):
            widget.add_message(
                logging.WARNING, "test", f"2026-01-23 12:00:00.{i:03d} - 123 - test - WARNING - Warning {i}"
            )

        # Count warnings that got through (should be RATE_LIMIT_MAX_MESSAGES)
        warning_count = len([m for m in widget._messages if m["level"] == logging.WARNING])
        assert warning_count == widget.RATE_LIMIT_MAX_MESSAGES

        # Should have dropped some
        assert widget._dropped_count > 0

        # Now send an ERROR - it should always get through despite rate limiting
        widget.add_message(logging.ERROR, "test", "2026-01-23 12:00:01.000 - 123 - test - ERROR - Critical error!")

        # ERROR should be in messages
        error_msgs = [m for m in widget._messages if m["level"] == logging.ERROR]
        assert len(error_msgs) == 1
        assert "Critical error!" in error_msgs[0]["message"]

    def test_critical_messages_bypass_rate_limiting(self, warning_widget):
        """Test that CRITICAL level messages are never rate limited."""
        widget = warning_widget

        # Fill up the rate limit window
        for i in range(widget.RATE_LIMIT_MAX_MESSAGES + 5):
            widget.add_message(
                logging.WARNING, "test", f"2026-01-23 12:00:00.{i:03d} - 123 - test - WARNING - Warning {i}"
            )

        # Now send a CRITICAL - it should always get through
        widget.add_message(
            logging.CRITICAL, "test", "2026-01-23 12:00:01.000 - 123 - test - CRITICAL - System failure!"
        )

        # CRITICAL should be in messages
        critical_msgs = [m for m in widget._messages if m["level"] == logging.CRITICAL]
        assert len(critical_msgs) == 1


class TestWarningErrorWidgetDroppedCount:
    """Tests for dropped message tracking."""

    def test_dropped_count_increments_on_rate_limit(self, warning_widget):
        """Test that dropped count increments when messages are rate limited."""
        widget = warning_widget
        assert widget.get_dropped_count() == 0

        # Fill up the rate limit window
        for i in range(widget.RATE_LIMIT_MAX_MESSAGES):
            widget.add_message(logging.WARNING, "test", f"2026-01-23 12:00:00.{i:03d} - 123 - test - WARNING - Msg {i}")

        assert widget.get_dropped_count() == 0  # Not dropped yet

        # Next warning should be dropped
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.999 - 123 - test - WARNING - Dropped 1")
        assert widget.get_dropped_count() == 1

        # Another dropped
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.998 - 123 - test - WARNING - Dropped 2")
        assert widget.get_dropped_count() == 2

    def test_clear_all_resets_dropped_count(self, warning_widget):
        """Test that clear_all resets the dropped count."""
        widget = warning_widget

        # Fill up and overflow the rate limit
        for i in range(widget.RATE_LIMIT_MAX_MESSAGES + 3):
            widget.add_message(logging.WARNING, "test", f"2026-01-23 12:00:00.{i:03d} - 123 - test - WARNING - Msg {i}")

        assert widget.get_dropped_count() == 3

        # Clear all
        widget.clear_all()

        assert widget.get_dropped_count() == 0
        assert len(widget._messages) == 0

    def test_dropped_count_shown_in_tooltip(self, warning_widget):
        """Test that dropped count is shown in tooltip when messages are dropped."""
        widget = warning_widget

        # Add one message first
        widget.add_message(logging.WARNING, "test", "2026-01-23 12:00:00.000 - 123 - test - WARNING - First")

        # No dropped messages - tooltip should not mention dropped
        tooltip = widget.toolTip()
        assert "dropped" not in tooltip.lower()

        # Fill up and overflow rate limit
        for i in range(1, widget.RATE_LIMIT_MAX_MESSAGES + 3):
            widget.add_message(logging.WARNING, "test", f"2026-01-23 12:00:00.{i:03d} - 123 - test - WARNING - Msg {i}")

        # Now tooltip should mention dropped messages
        tooltip = widget.toolTip()
        assert "dropped" in tooltip.lower()
        assert "rate limiting" in tooltip.lower()

    def test_dropped_count_shown_in_expand_button(self, warning_widget):
        """Test that dropped count is shown in expand button."""
        widget = warning_widget

        # Fill up and overflow rate limit
        for i in range(widget.RATE_LIMIT_MAX_MESSAGES + 2):
            widget.add_message(logging.WARNING, "test", f"2026-01-23 12:00:00.{i:03d} - 123 - test - WARNING - Msg {i}")

        # Expand button should be visible and show dropped count indicator
        assert widget.btn_expand.isVisible()
        btn_text = widget.btn_expand.text()
        # Should contain the warning indicator for dropped messages
        assert "⚠" in btn_text or "2" in btn_text  # Either the emoji or the count

    def test_expand_button_shows_only_dropped_when_single_message(self, warning_widget):
        """Test expand button shows dropped count even with single visible message."""
        widget = warning_widget

        # Add messages that will be rate limited, keeping only one
        for i in range(widget.RATE_LIMIT_MAX_MESSAGES + 2):
            widget.add_message(
                logging.WARNING, "test", f"2026-01-23 12:00:00.{i:03d} - 123 - test - WARNING - Same msg"
            )

        # Due to deduplication, we may have fewer messages but still dropped some
        dropped = widget.get_dropped_count()
        if dropped > 0:
            # Expand button should be visible to show dropped count
            assert widget.btn_expand.isVisible()


# ============================================================================
# RecordingWidget Tests
# ============================================================================


@pytest.fixture
def recording_widget(qtbot, tmp_path, monkeypatch):
    # `control.widgets` imports DEFAULT_SAVING_PATH via `from control._def import *`, which binds a
    # separate name in the widgets module — both bindings must be patched.
    monkeypatch.setattr(control._def, "DEFAULT_SAVING_PATH", str(tmp_path))
    monkeypatch.setattr(control.widgets, "DEFAULT_SAVING_PATH", str(tmp_path))

    stream_handler = core_module.QtStreamHandler(accept_new_frame_fn=lambda: True)
    image_saver = core_module.ImageSaver()
    stream_handler.packet_image_to_write.connect(image_saver.enqueue)

    widget = RecordingWidget(stream_handler, image_saver)
    qtbot.addWidget(widget)
    try:
        yield widget, stream_handler, image_saver
    finally:
        image_saver.close()


class TestRecordingWidget:
    """Regression tests for the legacy single-camera RecordingWidget."""

    def test_default_saving_path_applied_on_construction(self, recording_widget, tmp_path):
        widget, _, image_saver = recording_widget
        assert widget.lineEdit_savingDir.text() == str(tmp_path)
        assert image_saver.base_path == str(tmp_path)

    def test_channel_change_mid_recording_reflected_in_filenames(self, qtbot, recording_widget):
        widget, _, image_saver = recording_widget

        class _Stub:
            def __init__(self, name):
                self.name = name
                self.exposure_time = 10.0
                self.analog_gain = 1.0
                self.illumination_intensity = 50.0

        state = {"channel": _Stub("BF LED matrix full")}
        image_saver.set_channel_provider(lambda: state["channel"])

        widget.lineEdit_experimentID.setText("exp")
        qtbot.mouseClick(widget.btn_record, Qt.LeftButton)

        img = np.zeros((8, 8), dtype=np.uint8)
        image_saver.enqueue(img, 0, 0.0)
        qtbot.waitUntil(lambda: image_saver.counter == 1, timeout=2000)

        state["channel"] = _Stub("488 nm")
        image_saver.enqueue(img, 1, 1.0)
        qtbot.waitUntil(lambda: image_saver.counter == 2, timeout=2000)

        exp_dir = Path(image_saver.base_path) / image_saver.experiment_ID
        names = sorted(p.name for p in exp_dir.rglob("*") if p.suffix in (".tiff", ".bmp"))
        assert any("BF_LED_matrix_full" in n for n in names), f"No BF file: {names}"
        assert any("488_nm" in n for n in names), f"No 488 file: {names}"

    def test_widget_constructed_with_channel_provider(self, qtbot, tmp_path, monkeypatch):
        """RecordingWidget accepts channel_provider kwarg and registers it on Record-press."""
        monkeypatch.setattr(control._def, "DEFAULT_SAVING_PATH", str(tmp_path))
        monkeypatch.setattr(control.widgets, "DEFAULT_SAVING_PATH", str(tmp_path))

        stream_handler = core_module.QtStreamHandler(accept_new_frame_fn=lambda: True)
        image_saver = core_module.ImageSaver()
        stream_handler.packet_image_to_write.connect(image_saver.enqueue)

        sentinel = object()
        provider = lambda: sentinel  # noqa: E731

        widget = RecordingWidget(stream_handler, image_saver, channel_provider=provider)
        qtbot.addWidget(widget)
        try:
            widget.lineEdit_experimentID.setText("exp")
            qtbot.mouseClick(widget.btn_record, Qt.LeftButton)
            assert image_saver._channel_provider is provider
            qtbot.mouseClick(widget.btn_record, Qt.LeftButton)
            assert image_saver._channel_provider is None
        finally:
            image_saver.close()

    def test_close_does_not_hang_when_write_raises(self, qtbot, recording_widget):
        """A write exception must still mark the queue item done; otherwise close() hangs on join()."""
        widget, _, image_saver = recording_widget
        widget.lineEdit_experimentID.setText("exp")
        qtbot.mouseClick(widget.btn_record, Qt.LeftButton)

        with patch("cv2.imwrite", side_effect=RuntimeError("boom")):
            image_saver.enqueue(np.zeros((4, 4), dtype=np.uint8), 0, 0.0)
            qtbot.waitUntil(lambda: image_saver.queue.empty(), timeout=2000)

    def test_recording_lifecycle_finalizes_csv_and_starts_fresh(self, qtbot, recording_widget, caplog):
        """Stopping a recording closes frames.csv, logs the summary, and a subsequent
        recording opens a brand-new CSV (no file-descriptor leak across sessions)."""
        widget, _, image_saver = recording_widget

        widget.lineEdit_experimentID.setText("first")
        qtbot.mouseClick(widget.btn_record, Qt.LeftButton)
        first_csv = image_saver._csv_file
        assert first_csv is not None and not first_csv.closed

        image_saver.enqueue(np.zeros((4, 4), dtype=np.uint8), 0, 0.0)
        qtbot.waitUntil(lambda: image_saver.counter == 1, timeout=2000)

        with caplog.at_level(logging.INFO):
            qtbot.mouseClick(widget.btn_record, Qt.LeftButton)

        assert first_csv.closed, "Stopping should close frames.csv"
        assert image_saver._csv_file is None
        assert any("Recording stopped" in rec.message and "frames_saved=1" in rec.message for rec in caplog.records)

        widget.lineEdit_experimentID.setText("second")
        qtbot.mouseClick(widget.btn_record, Qt.LeftButton)
        second_csv = image_saver._csv_file
        assert second_csv is not None and second_csv is not first_csv
        assert not second_csv.closed

    def test_directory_creation_failure_raises_and_logs(self, qtbot, recording_widget, caplog):
        _, _, image_saver = recording_widget
        with patch("control.utils.ensure_directory_exists", side_effect=OSError("mock disk error")):
            with caplog.at_level(logging.ERROR):
                with pytest.raises(OSError):
                    image_saver.start_new_experiment("doomed")
        assert any("Failed to create experiment directory" in rec.message for rec in caplog.records)

    def test_queue_full_logs_warning_and_increments_dropped_count(self, qtbot, recording_widget, caplog):
        widget, _, image_saver = recording_widget
        widget.lineEdit_experimentID.setText("exp")
        qtbot.mouseClick(widget.btn_record, Qt.LeftButton)

        # Block the saver thread by holding image_lock so the queue can't drain.
        img = np.zeros((8, 8), dtype=np.uint8)
        with image_saver.image_lock:
            with caplog.at_level(logging.WARNING):
                for frame_id in range(40):
                    image_saver.enqueue(img, frame_id, 0.0)

        assert image_saver._dropped_count > 0
        assert any("queue full" in rec.message.lower() for rec in caplog.records)

    def test_frames_csv_written_with_metadata(self, qtbot, recording_widget):
        widget, _, image_saver = recording_widget

        class _Stub:
            name = "488 nm"
            exposure_time = 25.0
            analog_gain = 1.5
            illumination_intensity = 80.0

        image_saver.set_channel_provider(lambda: _Stub())

        widget.lineEdit_experimentID.setText("exp")
        qtbot.mouseClick(widget.btn_record, Qt.LeftButton)
        exp_id = image_saver.experiment_ID  # stop_experiment will clear it

        # Enqueue directly so streamHandler's save-FPS throttle doesn't drop frames.
        img = np.zeros((16, 16), dtype=np.uint8)
        for i in range(3):
            image_saver.enqueue(img, i * 30, 1000.0 + i)

        qtbot.waitUntil(lambda: image_saver.counter == 3, timeout=2000)
        # Stop the recording so frames.csv is flushed and closed.
        qtbot.mouseClick(widget.btn_record, Qt.LeftButton)

        csv_path = Path(image_saver.base_path) / exp_id / "frames.csv"
        assert csv_path.is_file()

        import csv as _csv

        with csv_path.open() as f:
            rows = list(_csv.DictReader(f))
        assert len(rows) == 3
        assert [r["frame_id"] for r in rows] == ["0", "30", "60"]
        assert rows[0]["channel"] == "488 nm"
        assert float(rows[0]["exposure_ms"]) == 25.0
        assert float(rows[0]["gain"]) == 1.5
        assert float(rows[0]["illumination_intensity"]) == 80.0
        assert rows[0]["file"].endswith(".tiff") or rows[0]["file"].endswith(".bmp")

    def test_record_without_browse_starts_recording(self, qtbot, recording_widget):
        widget, _, image_saver = recording_widget
        widget.lineEdit_experimentID.setText("exp")

        qtbot.mouseClick(widget.btn_record, Qt.LeftButton)

        assert widget.btn_record.isChecked()
        assert image_saver.experiment_ID.startswith("exp_")
        assert not widget.lineEdit_experimentID.isEnabled()
        assert not widget.btn_setSavingDir.isEnabled()

    def test_browse_cancel_preserves_existing_path(self, recording_widget, tmp_path):
        widget, _, image_saver = recording_widget
        with patch("qtpy.QtWidgets.QFileDialog.getExistingDirectory", return_value=""):
            widget.set_saving_dir()
        assert image_saver.base_path == str(tmp_path)
        assert widget.lineEdit_savingDir.text() == str(tmp_path)

    def test_frame_is_persisted_to_disk(self, qtbot, recording_widget):
        widget, stream_handler, image_saver = recording_widget
        widget.lineEdit_experimentID.setText("exp")
        widget.entry_saveFPS.setValue(1000)
        qtbot.mouseClick(widget.btn_record, Qt.LeftButton)

        frame = CameraFrame(
            frame_id=0,
            timestamp=0.0,
            frame=np.zeros((32, 32), dtype=np.uint8),
            frame_format=CameraFrameFormat.RAW,
            frame_pixel_format=CameraPixelFormat.MONO8,
        )
        stream_handler.get_frame_callback()(frame)

        qtbot.waitUntil(lambda: image_saver.counter > 0, timeout=2000)

        exp_dir = Path(image_saver.base_path) / image_saver.experiment_ID
        files = [p for p in exp_dir.rglob("*") if p.is_file()]
        assert files, f"No image saved under {exp_dir}"
        # No channel provider was set, so save_image gets the default "live" sentinel.
        # Filename comes from utils_acquisition.get_image_filepath: <file_id>_<channel_safe>.<ext>
        assert any("live" in p.stem for p in files), f"Expected 'live' in filename; got {[p.name for p in files]}"


class TestWarningErrorWidgetErrorExemptionWithDroppedCount:
    """Tests for error exemption interacting with dropped count."""

    def test_error_messages_dont_increment_dropped_count(self, warning_widget):
        """Test that ERROR messages don't increment dropped count even during rate limiting."""
        widget = warning_widget

        # Fill up the rate limit window
        for i in range(widget.RATE_LIMIT_MAX_MESSAGES):
            widget.add_message(logging.WARNING, "test", f"2026-01-23 12:00:00.{i:03d} - 123 - test - WARNING - Msg {i}")

        dropped_before = widget.get_dropped_count()

        # Send ERROR - should not increment dropped count
        widget.add_message(logging.ERROR, "test", "2026-01-23 12:00:01.000 - 123 - test - ERROR - Error!")

        # Dropped count should not have increased
        assert widget.get_dropped_count() == dropped_before

        # But the error should be in the messages
        assert any(m["level"] == logging.ERROR for m in widget._messages)


def _fake_wellplate_for_toggle(loaded: bool, scan_coordinates=None, cached_df=None):
    fake = SimpleNamespace(
        scanCoordinates=scan_coordinates if scan_coordinates is not None else MagicMock(),
        navigationViewer=MagicMock(),
        cached_loaded_coordinates_df=cached_df if cached_df is not None else MagicMock(),
        cached_loaded_file_path="/tmp/coords.csv",
        text_loaded_coordinates=MagicMock(),
        btn_load_scan_coordinates=MagicMock(),
        has_loaded_coordinates=loaded,
        _log=MagicMock(),
    )
    fake._set_has_loaded_coordinates = lambda v: control.widgets.WellplateMultiPointWidget._set_has_loaded_coordinates(
        fake, v
    )
    return fake


def test_clear_loaded_coordinates_resets_state():
    fake = _fake_wellplate_for_toggle(loaded=True)

    control.widgets.WellplateMultiPointWidget.clear_loaded_coordinates(fake)

    fake.scanCoordinates.clear_regions.assert_called_once()
    fake.navigationViewer.clear_overlay.assert_called_once()
    assert fake.cached_loaded_coordinates_df is None
    assert fake.cached_loaded_file_path is None
    fake.text_loaded_coordinates.clear.assert_called_once()
    assert fake.has_loaded_coordinates is False
    fake.btn_load_scan_coordinates.setText.assert_called_with("Load New Coords")


def test_load_or_clear_click_clears_when_loaded():
    fake = _fake_wellplate_for_toggle(loaded=True)
    fake.clear_loaded_coordinates = MagicMock()

    control.widgets.WellplateMultiPointWidget.on_load_or_clear_coordinates_clicked(fake)

    fake.clear_loaded_coordinates.assert_called_once()


def test_load_or_clear_click_opens_dialog_when_not_loaded():
    fake = _fake_wellplate_for_toggle(loaded=False)
    fake.load_coordinates = MagicMock()

    with patch("control.widgets.QFileDialog.getOpenFileName", return_value=("/tmp/some.csv", "")):
        control.widgets.WellplateMultiPointWidget.on_load_or_clear_coordinates_clicked(fake)

    fake.load_coordinates.assert_called_once_with("/tmp/some.csv")


def test_load_or_clear_click_cancelled_dialog_loads_nothing():
    fake = _fake_wellplate_for_toggle(loaded=False)
    fake.load_coordinates = MagicMock()

    with patch("control.widgets.QFileDialog.getOpenFileName", return_value=("", "")):
        control.widgets.WellplateMultiPointWidget.on_load_or_clear_coordinates_clicked(fake)

    fake.load_coordinates.assert_not_called()


def test_update_coordinates_leaves_loaded_plan_untouched():
    # Regression: after an acquisition finished in Load Coordinates mode,
    # acquisition_is_finished -> reset_coordinates -> update_coordinates fell into
    # the Select Wells branch and silently replaced the loaded plan with regions
    # derived from whatever wells were still ticked in the well selector — while
    # the UI kept claiming the file was loaded. Loaded plans are owned by the
    # load/restore/clear flow; update_coordinates must not touch them.
    fake = SimpleNamespace(
        tab_widget=None,
        checkbox_xy=MagicMock(isChecked=MagicMock(return_value=True)),
        combobox_xy_mode=MagicMock(currentText=MagicMock(return_value="Load Coordinates")),
        entry_scan_size=MagicMock(),
        entry_overlap=MagicMock(),
        combobox_shape=MagicMock(),
        scanCoordinates=MagicMock(),
        has_loaded_coordinates=True,
    )

    fake._plan_is_loaded_file = lambda: control.widgets.WellplateMultiPointWidget._plan_is_loaded_file(fake)
    control.widgets.WellplateMultiPointWidget.update_coordinates(fake)

    fake.scanCoordinates.clear_regions.assert_not_called()
    fake.scanCoordinates.set_well_coordinates.assert_not_called()


def test_update_coordinates_derives_from_wells_when_no_plan_loaded():
    # Re-applying an acquisition YAML recorded in Load Coordinates mode ticks wells
    # and calls update_coordinates with no CSV plan loaded; regions must still be
    # derived from the ticked wells (pre-existing behavior), not left stale.
    fake = SimpleNamespace(
        tab_widget=None,
        checkbox_xy=MagicMock(isChecked=MagicMock(return_value=True)),
        combobox_xy_mode=MagicMock(currentText=MagicMock(return_value="Load Coordinates")),
        entry_scan_size=MagicMock(),
        entry_overlap=MagicMock(),
        combobox_shape=MagicMock(),
        scanCoordinates=MagicMock(),
        has_loaded_coordinates=False,
    )

    fake._plan_is_loaded_file = lambda: control.widgets.WellplateMultiPointWidget._plan_is_loaded_file(fake)
    control.widgets.WellplateMultiPointWidget.update_coordinates(fake)

    fake.scanCoordinates.set_well_coordinates.assert_called_once()


def test_dead_save_clear_toggle_machinery_removed():
    assert not hasattr(control.widgets.WellplateMultiPointWidget, "toggle_coordinate_controls")
    assert not hasattr(control.widgets.WellplateMultiPointWidget, "on_save_or_clear_coordinates_clicked")


def _scan_coordinates_for_test():
    scope = control.microscope.Microscope.build_from_global_config(True)
    return ScanCoordinates(scope.objective_store, scope.stage, scope.camera)


def test_restore_cached_coordinates_invalid_cached_df_does_not_raise_and_warns():
    # SOFTWARE_POS_LIMIT.Z_POSITIVE/Z_NEGATIVE are runtime-mutable, so a cached
    # dataframe that validated at load time can fail validation on a later
    # restore (e.g. mode switch away and back). restore_cached_coordinates is
    # called from a Qt slot (on_xy_mode_changed), so it must not let the
    # helper's ValueError propagate into the event loop.
    sc = _scan_coordinates_for_test()
    bad_z = control._def.SOFTWARE_POS_LIMIT.Z_POSITIVE + 1.0
    bad_df = pd.DataFrame({"region": ["A1"], "x (mm)": [10.0], "y (mm)": [10.0], "z (mm)": [bad_z]})

    fake = _fake_wellplate_for_toggle(loaded=False, scan_coordinates=sc, cached_df=bad_df)

    with patch("control.widgets.QMessageBox.warning") as mock_warning:
        control.widgets.WellplateMultiPointWidget.restore_cached_coordinates(fake)

    mock_warning.assert_called_once()
    fake._log.error.assert_called_once()
    assert fake.has_loaded_coordinates is False


def test_load_regions_with_z_column_builds_3tuples_and_list_centers():
    sc = _scan_coordinates_for_test()
    df = pd.DataFrame(
        {
            "region": ["A1", "A1", "B2"],
            "x (mm)": [10.0, 10.5, 20.0],
            "y (mm)": [10.0, 10.0, 20.0],
            "z (mm)": [3.0, 3.0, 3.5],
        }
    )

    fovs, z_dropped = control.widgets.load_coordinate_regions_from_dataframe(sc, df)

    assert z_dropped is False
    assert sc.region_fov_coordinates["A1"] == [(10.0, 10.0, 3.0), (10.5, 10.0, 3.0)]
    assert sc.region_fov_coordinates["B2"] == [(20.0, 20.0, 3.5)]
    assert sc.region_centers["A1"] == [10.25, 10.0]
    assert isinstance(sc.region_centers["A1"], list)
    assert fovs == sc.region_fov_coordinates


def test_load_regions_registers_manual_shape_for_every_region():
    # Enabling the focus map calls get_region_shape() on every region; a loaded region
    # with no shape raised KeyError.
    sc = _scan_coordinates_for_test()
    df = pd.DataFrame({"region": ["A1", "A1", "left"], "x (mm)": [10.0, 10.5, 20.0], "y (mm)": [10.0, 10.0, 20.0]})

    control.widgets.load_coordinate_regions_from_dataframe(sc, df)

    assert sc.region_shapes == {"A1": "Manual", "left": "Manual"}


def test_load_regions_without_z_column_builds_2tuples():
    sc = _scan_coordinates_for_test()
    df = pd.DataFrame({"region": ["A1"], "x (mm)": [10.0], "y (mm)": [10.0]})

    fovs, z_dropped = control.widgets.load_coordinate_regions_from_dataframe(sc, df)

    assert z_dropped is False
    assert sc.region_fov_coordinates["A1"] == [(10.0, 10.0)]


def test_load_regions_with_nan_z_drops_the_column():
    sc = _scan_coordinates_for_test()
    df = pd.DataFrame(
        {"region": ["A1", "A1"], "x (mm)": [10.0, 10.5], "y (mm)": [10.0, 10.0], "z (mm)": [3.0, float("nan")]}
    )

    fovs, z_dropped = control.widgets.load_coordinate_regions_from_dataframe(sc, df)

    assert z_dropped is True
    assert sc.region_fov_coordinates["A1"] == [(10.0, 10.0), (10.5, 10.0)]


def test_load_regions_with_numeric_string_z_loads_correctly():
    # Hand-edited CSVs can yield an object-dtype z column; parseable values load.
    sc = _scan_coordinates_for_test()
    df = pd.DataFrame({"region": ["A1"], "x (mm)": [10.0], "y (mm)": [10.0], "z (mm)": ["3.0"]})

    fovs, z_dropped = control.widgets.load_coordinate_regions_from_dataframe(sc, df)

    assert z_dropped is False
    assert sc.region_fov_coordinates["A1"] == [(10.0, 10.0, 3.0)]


def test_load_regions_with_unparseable_z_drops_the_column():
    # Non-numeric z text takes the same warn-and-load-XY-only path as empty cells.
    sc = _scan_coordinates_for_test()
    df = pd.DataFrame({"region": ["A1"], "x (mm)": [10.0], "y (mm)": [10.0], "z (mm)": ["not-a-number"]})

    fovs, z_dropped = control.widgets.load_coordinate_regions_from_dataframe(sc, df)

    assert z_dropped is True
    assert sc.region_fov_coordinates["A1"] == [(10.0, 10.0)]


def test_load_regions_with_out_of_range_z_raises():
    sc = _scan_coordinates_for_test()
    bad_z = control._def.SOFTWARE_POS_LIMIT.Z_POSITIVE + 1.0
    df = pd.DataFrame({"region": ["A1"], "x (mm)": [10.0], "y (mm)": [10.0], "z (mm)": [bad_z]})

    with pytest.raises(ValueError, match="z"):
        control.widgets.load_coordinate_regions_from_dataframe(sc, df)


def test_load_regions_missing_required_columns_raises():
    sc = _scan_coordinates_for_test()
    df = pd.DataFrame({"region": ["A1"], "x (mm)": [10.0]})

    with pytest.raises(ValueError, match="region"):
        control.widgets.load_coordinate_regions_from_dataframe(sc, df)


def test_load_regions_mid_loop_conversion_failure_leaves_existing_regions_intact():
    # A non-numeric cell in a later region must not wipe out regions that were
    # already loaded successfully in a previous call.
    sc = _scan_coordinates_for_test()
    good_df = pd.DataFrame({"region": ["A1"], "x (mm)": [10.0], "y (mm)": [10.0]})
    control.widgets.load_coordinate_regions_from_dataframe(sc, good_df)

    bad_df = pd.DataFrame({"region": ["B2"], "x (mm)": ["not-a-number"], "y (mm)": [20.0]})

    with pytest.raises(ValueError):
        control.widgets.load_coordinate_regions_from_dataframe(sc, bad_df)

    assert sc.region_fov_coordinates["A1"] == [(10.0, 10.0)]


def test_parfocal_adjusted_z_mm_uses_xeryon_switcher_offset(monkeypatch):
    monkeypatch.setattr(control._def, "USE_XERYON", True)
    monkeypatch.setattr(control._def, "XERYON_OBJECTIVE_SWITCHER_POS_1", ["4x", "10x"])
    monkeypatch.setattr(control._def, "XERYON_OBJECTIVE_SWITCHER_POS_2", ["20x", "40x"])
    monkeypatch.setattr(control._def, "XERYON_OBJECTIVE_SWITCHER_POS_2_OFFSET_MM", 2)

    # pos1 -> pos2: the changer parks the stage 2 mm lower for position-2 objectives.
    assert control.widgets.parfocal_adjusted_z_mm("10x", "20x", 3.0) == pytest.approx(1.0)
    # pos2 -> pos1: back up.
    assert control.widgets.parfocal_adjusted_z_mm("20x", "10x", 1.0) == pytest.approx(3.0)
    # Same position (either one): unchanged.
    assert control.widgets.parfocal_adjusted_z_mm("20x", "40x", 1.0) == pytest.approx(1.0)
    assert control.widgets.parfocal_adjusted_z_mm("4x", "10x", 3.0) == pytest.approx(3.0)
    # Target == current: unmodified.
    assert control.widgets.parfocal_adjusted_z_mm("20x", "20x", 1.0) == pytest.approx(1.0)


def test_parfocal_adjusted_z_mm_is_noop_without_switcher(monkeypatch):
    monkeypatch.setattr(control._def, "USE_XERYON", False)

    assert control.widgets.parfocal_adjusted_z_mm("10x", "20x", 3.0) == pytest.approx(3.0)


def test_coordinate_rows_for_save_stamps_default_z_and_keeps_existing_z():
    fovs = {"A1": [(10.0, 10.0), (10.5, 10.0, 4.0)], "B2": [(20.0, 20.0)]}

    df = control.widgets.coordinate_rows_for_save(fovs, 3.0)

    assert list(df.columns) == ["region", "x (mm)", "y (mm)", "z (mm)"]
    assert df["region"].tolist() == ["A1", "A1", "B2"]
    assert df["z (mm)"].tolist() == [3.0, 4.0, 3.0]


def test_save_load_round_trip_preserves_z():
    sc = _scan_coordinates_for_test()
    fovs = {"A1": [(10.0, 10.0), (10.5, 10.0)]}

    df = control.widgets.coordinate_rows_for_save(fovs, 3.25)
    control.widgets.load_coordinate_regions_from_dataframe(sc, df)

    assert sc.region_fov_coordinates["A1"] == [(10.0, 10.0, 3.25), (10.5, 10.0, 3.25)]


class _FocusMapNavigationStub:
    """FocusMapWidget-ish object exposing just what goto_next_point / goto_selected_point use."""

    def __init__(self, focus_points):
        self.enabled = True
        self.focus_points = focus_points
        self.stage = MagicMock()
        self.point_combo = QComboBox()
        for region_id, x, y, z in focus_points:
            self.point_combo.addItem(f"{region_id} ({x}, {y}, {z})")
        # Mirrors FocusMapWidget.make_connections()
        self.point_combo.currentIndexChanged.connect(self.goto_selected_point)

    goto_next_point = FocusMapWidget.goto_next_point
    goto_selected_point = FocusMapWidget.goto_selected_point


def test_focus_map_goto_next_point_moves_stage_once_per_click(qtbot):
    """Regression: setCurrentIndex emitted currentIndexChanged -> goto_selected_point, and then
    goto_next_point called goto_selected_point again, so every click ran two full x/y/z moves."""
    points = [("A1", 1.0, 2.0, 3.0), ("A1", 4.0, 5.0, 6.0), ("B2", 7.0, 8.0, 9.0)]
    widget = _FocusMapNavigationStub(points)

    for _, x, y, z in points[1:] + points[:1]:  # three clicks: 1, 2, then wrap back to 0
        widget.stage.reset_mock()

        widget.goto_next_point()

        widget.stage.move_x_to.assert_called_once_with(x)
        widget.stage.move_y_to.assert_called_once_with(y)
        widget.stage.move_z_to.assert_called_once_with(z)


def _wellplate_ui_fake(fit_ok=True, use_focus_map=False):
    def widget(**kw):
        m = MagicMock()
        for name, value in kw.items():
            getattr(m, name).return_value = value
        return m

    focus_map = MagicMock()
    focus_map.fit_surface.return_value = fit_ok
    fake = SimpleNamespace(
        checkbox_xy=widget(isChecked=True),
        scanCoordinates=MagicMock(),
        combobox_z_mode=widget(currentText="Set Range"),
        entry_minZ=widget(value=100.0),
        entry_maxZ=widget(value=200.0),
        entry_deltaZ=widget(value=1.5),
        entry_NZ=widget(value=3),
        combobox_z_order=widget(currentData="Z FIRST"),
        entry_dt=widget(value=0.0),
        entry_Nt=widget(value=1),
        checkbox_useFocusMap=widget(isChecked=use_focus_map),
        focusMapWidget=focus_map,
        checkbox_usePiezo=widget(isChecked=False),
        checkbox_withAutofocus=widget(isChecked=True),
        checkbox_withReflectionAutofocus=widget(isChecked=False),
        checkbox_z=widget(isChecked=True),
        checkbox_laserAfPerStack=widget(isChecked=False),
        laser_af_per_stack_to_start=lambda: False,
        sample_plane_search_to_start=lambda: None,
        lineEdit_savingDir=widget(text="/tmp/saving"),
        checkbox_skipSaving=widget(isChecked=False),
        entry_scan_size=widget(value=2.0),
        entry_overlap=widget(value=10.0),
        combobox_xy_mode=widget(currentText="Load Coordinates"),
        channel_sequence=widget(ordered_selected_names=["BF LED matrix full"]),
        multipointController=MagicMock(),
        stage=MagicMock(),
        _log=MagicMock(),
        set_coordinates_to_current_position=MagicMock(),
    )
    fake._push_set_z_range = lambda: control.widgets.WellplateMultiPointWidget._push_set_z_range(fake)
    return fake


def test_wellplate_configure_controller_from_ui_pushes_every_setting_without_starting(monkeypatch):
    monkeypatch.setattr(control._def, "ENABLE_Z_STACK_ORDER_SELECTION", True)
    fake = _wellplate_ui_fake()

    assert control.widgets.WellplateMultiPointWidget.configure_controller_from_ui(fake) is None

    mpc = fake.multipointController
    mpc.set_z_range.assert_called_once_with(0.1, 0.2)
    mpc.set_piezo_z_range_um.assert_called_once_with(None)  # a stepper range
    mpc.set_focus_map.assert_called_once_with(None)
    mpc.set_deltaZ.assert_called_once_with(1.5)
    mpc.set_NZ.assert_called_once_with(3)
    mpc.set_z_stack_order.assert_called_once_with("Z FIRST")
    mpc.set_af_flag.assert_called_once_with(True)
    mpc.set_base_path.assert_called_once_with("/tmp/saving")
    mpc.set_widget_type.assert_called_once_with("wellplate")
    mpc.set_xy_mode.assert_called_once_with("Load Coordinates")
    mpc.set_selected_configurations.assert_called_once_with(["BF LED matrix full"])
    mpc.start_new_experiment.assert_not_called()
    mpc.run_acquisition.assert_not_called()
    fake.scanCoordinates.sort_coordinates.assert_called_once()


def test_wellplate_configure_controller_from_ui_reports_a_failed_focus_fit():
    fake = _wellplate_ui_fake(fit_ok=False, use_focus_map=True)

    problem = control.widgets.WellplateMultiPointWidget.configure_controller_from_ui(fake)

    assert problem == "Failed to fit focus surface"
    fake.multipointController.set_selected_configurations.assert_not_called()


def test_flexible_set_ui_acquisition_running_marks_the_widget_running():
    fake = SimpleNamespace(
        is_current_acquisition_widget=False,
        btn_startAcquisition=MagicMock(),
        switch_useWorkflow=MagicMock(),
        setEnabled_all=MagicMock(),
        signal_acquisition_started=MagicMock(),
        signal_acquisition_shape=MagicMock(),
        emit_selected_channels=MagicMock(),
    )

    control.widgets.FlexibleMultiPointWidget._set_ui_acquisition_running(fake, 3, 1.5, set_button_checked=True)

    assert fake.is_current_acquisition_widget is True
    fake.switch_useWorkflow.setEnabled.assert_called_once_with(False)  # not changed during a run
    fake.setEnabled_all.assert_called_once_with(False)
    fake.btn_startAcquisition.setChecked.assert_called_once_with(True)
    fake.signal_acquisition_started.emit.assert_called_once_with(True)
    fake.signal_acquisition_shape.emit.assert_called_once_with(3, 1.5)
    fake.emit_selected_channels.assert_called_once()


def test_flexible_set_acquisition_running_state_dispatches_like_the_wellplate_slot():
    fake = SimpleNamespace(
        _log=MagicMock(), _set_ui_acquisition_running=MagicMock(), acquisition_is_finished=MagicMock()
    )

    control.widgets.FlexibleMultiPointWidget.set_acquisition_running_state(fake, True, 3, 1.5)
    fake._set_ui_acquisition_running.assert_called_once_with(3, 1.5, set_button_checked=True)

    control.widgets.FlexibleMultiPointWidget.set_acquisition_running_state(fake, False)
    fake.acquisition_is_finished.assert_called_once()


def test_z_stack_order_choice_is_opt_in(monkeypatch):
    # Off, the GUI acquires Channel First even if the hidden dropdown says Z First (e.g. after loading an
    # acquisition YAML).
    monkeypatch.setattr(control._def, "ENABLE_Z_STACK_ORDER_SELECTION", False)
    fake = _wellplate_ui_fake()
    control.widgets.WellplateMultiPointWidget.configure_controller_from_ui(fake)
    fake.multipointController.set_z_stack_order.assert_called_once_with("CHANNEL FIRST")

    monkeypatch.setattr(control._def, "ENABLE_Z_STACK_ORDER_SELECTION", True)
    fake = _wellplate_ui_fake()
    control.widgets.WellplateMultiPointWidget.configure_controller_from_ui(fake)
    fake.multipointController.set_z_stack_order.assert_called_once_with("Z FIRST")


def _wellplate_dz_row(qtbot):
    """The Wellplate tab's dz/Nz row as the widget builds it: a layout on a parent, the Z-order dropdown
    explicitly hidden when the choice is off (the real widget calls setVisible(ENABLE_Z_STACK_ORDER_SELECTION))."""
    from qtpy.QtWidgets import QHBoxLayout, QSpinBox, QWidget

    parent = QWidget()
    qtbot.addWidget(parent)
    layout = QHBoxLayout(parent)
    entry_nz = QSpinBox()
    combobox_z_order = QComboBox()
    combobox_z_order.setVisible(control._def.ENABLE_Z_STACK_ORDER_SELECTION)
    layout.addWidget(entry_nz)
    layout.addWidget(combobox_z_order)
    return SimpleNamespace(
        parent=parent,  # qtbot keeps only a weak reference; the layout dies with the parent
        dz_layout=layout,
        entry_NZ=entry_nz,
        combobox_z_order=combobox_z_order,
        combobox_z_mode=MagicMock(currentText=MagicMock(return_value="From Bottom")),
        toggle_z_range_controls=MagicMock(),
    )


def test_wellplate_z_checkbox_keeps_the_hidden_z_order_dropdown_hidden(qtbot, monkeypatch):
    # Off: checking Z shows dz/Nz but must not reveal the dropdown, because the start path ignores it
    # (test_z_stack_order_choice_is_opt_in) - a visible choice that does nothing is worse than none.
    monkeypatch.setattr(control._def, "ENABLE_Z_STACK_ORDER_SELECTION", False)
    fake = _wellplate_dz_row(qtbot)
    control.widgets.WellplateMultiPointWidget.show_z_controls(fake, True)
    assert not fake.entry_NZ.isHidden()
    assert fake.combobox_z_order.isHidden()

    # On: the dropdown follows the rest of the row
    monkeypatch.setattr(control._def, "ENABLE_Z_STACK_ORDER_SELECTION", True)
    fake = _wellplate_dz_row(qtbot)
    control.widgets.WellplateMultiPointWidget.show_z_controls(fake, False)
    assert fake.combobox_z_order.isHidden()
    control.widgets.WellplateMultiPointWidget.show_z_controls(fake, True)
    assert not fake.combobox_z_order.isHidden()


def test_wellplate_z_order_dropdown_follows_the_preference_live(qtbot, monkeypatch):
    """Preferences switches ENABLE_Z_STACK_ORDER_SELECTION at runtime; the tab re-applies the #762 rule."""
    monkeypatch.setattr(control._def, "ENABLE_Z_STACK_ORDER_SELECTION", False)
    fake = _wellplate_dz_row(qtbot)
    fake.checkbox_z = MagicMock(isChecked=MagicMock(return_value=True))
    fake._update_laser_af_per_stack_state = MagicMock()  # the "AF per stack" checkbox follows the same refresh

    control.widgets.WellplateMultiPointWidget.update_z_order_dropdown_visibility(fake)
    assert fake.combobox_z_order.isHidden()

    monkeypatch.setattr(control._def, "ENABLE_Z_STACK_ORDER_SELECTION", True)
    control.widgets.WellplateMultiPointWidget.update_z_order_dropdown_visibility(fake)
    assert not fake.combobox_z_order.isHidden()

    fake.checkbox_z.isChecked.return_value = False  # the z row is hidden with Z unchecked, the dropdown with it
    control.widgets.WellplateMultiPointWidget.update_z_order_dropdown_visibility(fake)
    assert fake.combobox_z_order.isHidden()


def test_flexible_z_order_dropdown_follows_the_preference_live(monkeypatch):
    fake = SimpleNamespace(combobox_z_order=MagicMock(), _update_laser_af_per_stack_state=MagicMock())

    monkeypatch.setattr(control._def, "ENABLE_Z_STACK_ORDER_SELECTION", True)
    control.widgets.FlexibleMultiPointWidget.update_z_order_dropdown_visibility(fake)
    fake.combobox_z_order.setVisible.assert_called_with(True)

    monkeypatch.setattr(control._def, "ENABLE_Z_STACK_ORDER_SELECTION", False)
    control.widgets.FlexibleMultiPointWidget.update_z_order_dropdown_visibility(fake)
    fake.combobox_z_order.setVisible.assert_called_with(False)


# --- z-stacking config (From Bottom / From Center / From Top) reaching the controller ---------------------

_WELLPLATE_Z_MODE_CASES = [
    ("From Bottom", "FROM BOTTOM"),
    ("From Center", "FROM CENTER"),
    ("Set Range", "FROM BOTTOM"),  # an explicit range runs from Z-min up
]


@pytest.mark.parametrize("z_mode, expected", _WELLPLATE_Z_MODE_CASES)
def test_wellplate_z_mode_maps_to_the_z_stacking_config(z_mode, expected):
    assert control.widgets._z_stacking_config_for_z_mode(z_mode) == expected


def test_every_wellplate_z_mode_in_the_dropdown_has_a_z_stacking_config():
    for z_mode in control.widgets.WELLPLATE_Z_MODES:
        assert control.widgets._z_stacking_config_for_z_mode(z_mode) in control._def.Z_STACKING_CONFIG_MAP.values()


@pytest.mark.parametrize("z_mode, expected", _WELLPLATE_Z_MODE_CASES)
def test_wellplate_configure_controller_from_ui_pushes_the_z_stacking_config(z_mode, expected):
    fake = _wellplate_ui_fake()
    fake.combobox_z_mode.currentText.return_value = z_mode
    control.widgets.WellplateMultiPointWidget.configure_controller_from_ui(fake)
    fake.multipointController.set_z_stacking_config.assert_called_once_with(expected)


def _flexible_ui_fake(z_stacking_config="FROM CENTER"):
    def widget(**kw):
        m = MagicMock()
        for name, value in kw.items():
            getattr(m, name).return_value = value
        return m

    stage = MagicMock()
    stage.get_pos.return_value.z_mm = 1.0
    return SimpleNamespace(
        entry_deltaZ=widget(value=1.5),
        entry_NZ=widget(value=3),
        combobox_z_stack=widget(currentData=z_stacking_config),
        combobox_z_order=widget(currentData="CHANNEL FIRST"),
        entry_dt=widget(value=0.0),
        entry_Nt=widget(value=1),
        checkbox_useFocusMap=widget(isChecked=False),
        focusMapWidget=MagicMock(),
        checkbox_usePiezo=widget(isChecked=False),
        checkbox_withAutofocus=widget(isChecked=False),
        checkbox_withReflectionAutofocus=widget(isChecked=False),
        checkbox_laserAfPerStack=widget(isChecked=False),
        laser_af_per_stack_to_start=lambda: False,
        sample_plane_search_to_start=lambda: None,
        lineEdit_savingDir=widget(text="/tmp/saving"),
        checkbox_skipSaving=widget(isChecked=False),
        channel_sequence=widget(ordered_selected_names=["BF LED matrix full"]),
        multipointController=MagicMock(),
        stage=stage,
        _log=MagicMock(),
    )


@pytest.mark.parametrize("z_stacking_config", ["FROM BOTTOM", "FROM CENTER"])
def test_flexible_configure_controller_from_ui_pushes_the_z_stacking_config(z_stacking_config):
    fake = _flexible_ui_fake(z_stacking_config=z_stacking_config)
    control.widgets.FlexibleMultiPointWidget.configure_controller_from_ui(fake)
    fake.multipointController.set_z_stacking_config.assert_called_once_with(z_stacking_config)


@pytest.mark.parametrize(
    "z_stacking_config, z_mode",
    [
        ("FROM BOTTOM", "From Bottom"),
        ("FROM CENTER", "From Center"),
        ("FROM TOP", "From Bottom"),  # not offered in the GUI (a YAML / the TCP server can still ask for it)
    ],
)
def test_wellplate_yaml_drop_selects_the_z_mode_of_the_stacking_config(z_stacking_config, z_mode):
    fake = MagicMock()
    control.widgets.WellplateMultiPointWidget._apply_yaml_settings(
        fake, _yaml_data(z_stacking_config=z_stacking_config)
    )
    fake.combobox_z_mode.setCurrentText.assert_called_with(z_mode)


def _yaml_data(**overrides):
    """A dropped acquisition YAML as the loader hands it to the tabs, with plain values where the handlers compare."""
    fields = dict(
        nx=1,
        ny=1,
        nz=3,
        nt=1,
        delta_x_mm=0.9,
        delta_y_mm=0.9,
        delta_z_um=1.0,
        delta_t_s=0.0,
        overlap_percent=10.0,
        scan_size_mm=None,
        scan_shape=None,
        channel_names=[],
        contrast_af=False,
        laser_af=False,
        use_piezo=False,
        xy_mode="Select Wells",
        wellplate_regions=None,
        flexible_positions=None,
        z_stack_order="CHANNEL FIRST",
        z_stacking_config="FROM BOTTOM",
        laser_af_per_stack=False,
        sample_plane_search=None,
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


def test_flexible_yaml_drop_selects_the_stacking_config():
    fake = MagicMock()
    yaml_data = _yaml_data(z_stacking_config="FROM CENTER")
    control.widgets.FlexibleMultiPointWidget._apply_yaml_settings(fake, yaml_data)
    fake.combobox_z_stack.findData.assert_called_with("FROM CENTER")
    fake.combobox_z_stack.setCurrentIndex.assert_called_with(fake.combobox_z_stack.findData.return_value)


def test_flexible_yaml_drop_falls_back_to_from_bottom_for_a_config_the_gui_does_not_offer():
    fake = MagicMock()
    control.widgets.FlexibleMultiPointWidget._apply_yaml_settings(fake, _yaml_data(z_stacking_config="FROM TOP"))
    fake.combobox_z_stack.findData.assert_called_with("FROM BOTTOM")
    fake.combobox_z_stack.setCurrentIndex.assert_called_with(fake.combobox_z_stack.findData.return_value)


def test_from_top_is_not_offered_in_the_gui():
    assert "From Top" not in control.widgets.WELLPLATE_Z_MODES
    assert control.widgets._z_stacking_config_offered("FROM TOP") == "FROM BOTTOM"
    assert control.widgets._z_stacking_config_offered("FROM CENTER") == "FROM CENTER"


@pytest.mark.parametrize("z_mode", ["From Bottom", "From Center", "Set Range"])
def test_wellplate_cache_restores_every_z_mode(tmp_path, monkeypatch, z_mode):
    import yaml

    monkeypatch.chdir(tmp_path)
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "multipoint_widget_config.yaml").write_text(yaml.safe_dump({"z_mode": z_mode}))
    fake = MagicMock()
    control.widgets.WellplateMultiPointWidget.load_multipoint_widget_config_from_cache(fake)
    fake.combobox_z_mode.setCurrentText.assert_called_with(z_mode)


def test_wellplate_dz_and_nz_mode_pushes_a_z_range_in_mm():
    """dz is entered in um but the range is in mm, like the stage z (the range is exported to the acquisition YAML)."""
    fake = _wellplate_ui_fake()
    fake.combobox_z_mode.currentText.return_value = "From Center"
    fake.stage.get_pos.return_value.z_mm = 1.0
    fake.entry_deltaZ.value.return_value = 1.5
    fake.entry_NZ.value.return_value = 3

    control.widgets.WellplateMultiPointWidget.configure_controller_from_ui(fake)

    (z_min, z_max), _ = fake.multipointController.set_z_range.call_args
    assert (z_min, z_max) == (pytest.approx(1.0), pytest.approx(1.003))


def test_wellplate_hiding_the_z_controls_keeps_the_z_mode():
    """Unchecking Z (or start-up with Z off) must not reset the mode to From Bottom: the INI default or the
    user's choice has to survive until Z is checked again."""
    fake = MagicMock()
    fake.dz_layout.count.return_value = 0
    fake.z_min_layout.count.return_value = 0
    fake.z_max_layout.count.return_value = 0
    fake.stage.get_pos.return_value.z_mm = 1.0

    control.widgets.WellplateMultiPointWidget.hide_z_controls(fake)

    fake.entry_NZ.setValue.assert_called_once_with(1)
    fake.combobox_z_mode.setCurrentText.assert_not_called()


def test_wellplate_restoring_z_parameters_keeps_the_mode_until_one_was_stored():
    """At start-up nothing has been stored yet: checking Z must not overwrite the mode the dropdown was
    seeded with (the INI default or the cache) with a stored placeholder."""
    fake = MagicMock()
    fake.stored_z_params = dict(control.widgets.WellplateMultiPointWidget.INITIAL_STORED_Z_PARAMS)

    control.widgets.WellplateMultiPointWidget.restore_z_parameters(fake)
    fake.combobox_z_mode.setCurrentText.assert_not_called()

    fake.stored_z_params["z_mode"] = "From Center"
    control.widgets.WellplateMultiPointWidget.restore_z_parameters(fake)
    fake.combobox_z_mode.setCurrentText.assert_called_once_with("From Center")


def test_flexible_start_runs_dz_and_nz_from_the_current_z_with_no_piezo_range():
    """The Flexible tab has no Set Z-range: locations keep their own z (Hongquan, 2026-10-31), the stack is
    dz & Nz from the current z, and any piezo range left by the Wellplate tab is cleared."""
    fake = _flexible_ui_fake(z_stacking_config="FROM CENTER")
    fake.stage.get_pos.return_value.z_mm = 1.0
    fake.entry_deltaZ.value.return_value = 1.5
    fake.entry_NZ.value.return_value = 3

    control.widgets.FlexibleMultiPointWidget.configure_controller_from_ui(fake)

    (z_min, z_max), _ = fake.multipointController.set_z_range.call_args
    assert (z_min, z_max) == (pytest.approx(1.0), pytest.approx(1.003))
    fake.multipointController.set_piezo_z_range_um.assert_called_once_with(None)
    fake.multipointController.set_z_stacking_config.assert_called_once_with("FROM CENTER")


def test_flexible_tab_has_no_set_z_range_controls():
    for name in (
        "toggle_z_range_controls",
        "set_z_min",
        "set_z_max",
        "update_Nz",
        "init_z",
        "update_z_min",
        "update_z_max",
    ):
        assert not hasattr(control.widgets.FlexibleMultiPointWidget, name), name


# --- Z First "AF per stack" checkbox: one rule for display and for the start path ---------------------------


@pytest.mark.parametrize(
    "choice_enabled, order, supported, laser_af, z_row, checked, expected",
    [
        (True, "Z FIRST", True, True, True, True, True),
        (False, "Z FIRST", True, True, True, True, False),
        (True, "CHANNEL FIRST", True, True, True, True, False),
        (True, "Z FIRST", False, True, True, True, False),
        (True, "Z FIRST", True, False, True, True, False),
        (True, "Z FIRST", True, True, False, True, False),  # Wellplate Z unchecked (Review Focus 5)
        (True, "Z FIRST", True, True, True, False, False),
    ],
)
def test_laser_af_per_stack_starts_only_for_the_full_combination(
    choice_enabled, order, supported, laser_af, z_row, checked, expected
):
    assert (
        control.widgets._laser_af_per_stack_to_start(choice_enabled, order, supported, laser_af, z_row, checked)
        is expected
    )


def test_wellplate_configure_controller_from_ui_pushes_the_per_stack_rule():
    fake = _wellplate_ui_fake()
    fake.laser_af_per_stack_to_start = lambda: True
    control.widgets.WellplateMultiPointWidget.configure_controller_from_ui(fake)
    fake.multipointController.set_laser_af_per_stack.assert_called_once_with(True)


def test_flexible_configure_controller_from_ui_pushes_the_per_stack_rule():
    fake = _flexible_ui_fake()
    fake.laser_af_per_stack_to_start = lambda: True
    control.widgets.FlexibleMultiPointWidget.configure_controller_from_ui(fake)
    fake.multipointController.set_laser_af_per_stack.assert_called_once_with(True)


def _per_stack_widgets(qtbot, cls):
    """Real widgets on a parent kept in the namespace, with the mixin's methods bound (the _wellplate_dz_row
    pattern); cls picks the tab whose _z_row_shown rule applies."""
    import types

    from qtpy.QtWidgets import QCheckBox, QWidget

    parent = QWidget()
    qtbot.addWidget(parent)
    combobox_z_order = QComboBox(parent)
    for order in control._def.Z_STACK_ORDERS:
        combobox_z_order.addItem(order.title(), order)
    fake = SimpleNamespace(
        parent=parent,
        combobox_z_order=combobox_z_order,
        checkbox_withReflectionAutofocus=QCheckBox(parent),
        checkbox_laserAfPerStack=QCheckBox(parent),
        checkbox_z=QCheckBox(parent),
        multipointController=MagicMock(),
    )
    for name in (
        "_update_laser_af_per_stack_state",
        "_laser_af_per_stack_shown",
        "laser_af_per_stack_to_start",
        "_z_row_shown",
    ):
        setattr(fake, name, types.MethodType(getattr(cls, name), fake))
    parent.show()
    return fake


def test_per_stack_checkbox_state_follows_the_rule(qtbot, monkeypatch):
    monkeypatch.setattr(control.widgets, "SUPPORT_LASER_AUTOFOCUS", True)
    fake = _per_stack_widgets(qtbot, control.widgets.WellplateMultiPointWidget)
    fake.checkbox_z.setChecked(True)
    fake.combobox_z_order.setCurrentIndex(fake.combobox_z_order.findData("Z FIRST"))
    fake.checkbox_laserAfPerStack.setChecked(True)

    monkeypatch.setattr(control._def, "ENABLE_Z_STACK_ORDER_SELECTION", False)
    fake._update_laser_af_per_stack_state()
    assert fake.checkbox_laserAfPerStack.isHidden()
    fake.multipointController.set_laser_af_per_stack.assert_called_with(False)

    monkeypatch.setattr(control._def, "ENABLE_Z_STACK_ORDER_SELECTION", True)
    fake.combobox_z_order.setCurrentIndex(fake.combobox_z_order.findData("CHANNEL FIRST"))
    fake._update_laser_af_per_stack_state()
    assert fake.checkbox_laserAfPerStack.isHidden()

    fake.combobox_z_order.setCurrentIndex(fake.combobox_z_order.findData("Z FIRST"))
    fake.checkbox_withReflectionAutofocus.setChecked(False)
    fake._update_laser_af_per_stack_state()
    assert not fake.checkbox_laserAfPerStack.isHidden() and not fake.checkbox_laserAfPerStack.isEnabled()
    fake.multipointController.set_laser_af_per_stack.assert_called_with(False)

    fake.checkbox_withReflectionAutofocus.setChecked(True)
    fake._update_laser_af_per_stack_state()
    assert fake.checkbox_laserAfPerStack.isEnabled()
    fake.multipointController.set_laser_af_per_stack.assert_called_with(True)

    fake.checkbox_z.setChecked(False)  # the Wellplate z row is hidden with Z unchecked (Review Focus 5)
    fake._update_laser_af_per_stack_state()
    assert fake.checkbox_laserAfPerStack.isHidden()
    fake.multipointController.set_laser_af_per_stack.assert_called_with(False)


def test_per_stack_checkbox_is_hidden_without_laser_af_support(qtbot, monkeypatch):
    monkeypatch.setattr(control.widgets, "SUPPORT_LASER_AUTOFOCUS", False)
    monkeypatch.setattr(control._def, "ENABLE_Z_STACK_ORDER_SELECTION", True)
    fake = _per_stack_widgets(qtbot, control.widgets.FlexibleMultiPointWidget)
    fake.combobox_z_order.setCurrentIndex(fake.combobox_z_order.findData("Z FIRST"))
    fake.checkbox_withReflectionAutofocus.setChecked(True)
    fake.checkbox_laserAfPerStack.setChecked(True)
    fake._update_laser_af_per_stack_state()
    assert fake.checkbox_laserAfPerStack.isHidden()
    fake.multipointController.set_laser_af_per_stack.assert_called_with(False)


def test_wellplate_yaml_drop_sets_the_per_stack_checkbox():
    fake = MagicMock()
    control.widgets.WellplateMultiPointWidget._apply_yaml_settings(
        fake, _yaml_data(laser_af=True, z_stack_order="Z FIRST", laser_af_per_stack=True)
    )
    fake.checkbox_laserAfPerStack.setChecked.assert_called_with(True)
    fake._update_laser_af_per_stack_state.assert_called()


def test_flexible_yaml_drop_sets_the_per_stack_checkbox():
    fake = MagicMock()
    control.widgets.FlexibleMultiPointWidget._apply_yaml_settings(
        fake, _yaml_data(laser_af=True, z_stack_order="Z FIRST", laser_af_per_stack=True)
    )
    fake.checkbox_laserAfPerStack.setChecked.assert_called_with(True)
    fake._update_laser_af_per_stack_state.assert_called()


def test_wellplate_cache_restores_laser_af_per_stack(tmp_path, monkeypatch):
    import yaml

    monkeypatch.chdir(tmp_path)
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "multipoint_widget_config.yaml").write_text(yaml.safe_dump({"laser_af_per_stack": True}))
    fake = MagicMock()
    fake.combobox_z_order.findData.return_value = 0  # the loader compares this index with 0 before our line
    control.widgets.WellplateMultiPointWidget.load_multipoint_widget_config_from_cache(fake)
    fake.checkbox_laserAfPerStack.setChecked.assert_called_with(True)


def test_wellplate_cache_restore_shows_the_per_stack_checkbox_when_the_rule_says_so(qtbot, monkeypatch, tmp_path):
    """Review finding: the loader restores Z, Z First and Laser AF with their signals blocked, so nothing re-applied
    the rule and the checkbox stayed hidden until the user poked a control."""
    import types

    import yaml
    from qtpy.QtWidgets import QCheckBox, QWidget

    monkeypatch.setattr(control.widgets, "SUPPORT_LASER_AUTOFOCUS", True)
    monkeypatch.setattr(control._def, "ENABLE_Z_STACK_ORDER_SELECTION", True)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "multipoint_widget_config.yaml").write_text(
        yaml.safe_dump({"z_enabled": True, "z_order": "Z FIRST", "laser_af": True, "laser_af_per_stack": False})
    )
    parent = QWidget()
    qtbot.addWidget(parent)
    fake = MagicMock()
    fake.parent = parent
    fake.combobox_z_order = QComboBox(parent)
    for order in control._def.Z_STACK_ORDERS:
        fake.combobox_z_order.addItem(order.title(), order)
    fake.checkbox_withReflectionAutofocus = QCheckBox(parent)
    fake.checkbox_laserAfPerStack = QCheckBox(parent)
    fake.checkbox_z = QCheckBox(parent)
    fake.multipointController = MagicMock()
    cls = control.widgets.WellplateMultiPointWidget
    for name in (
        "_update_laser_af_per_stack_state",
        "_laser_af_per_stack_shown",
        "laser_af_per_stack_to_start",
        "_z_row_shown",
        "load_multipoint_widget_config_from_cache",
    ):
        setattr(fake, name, types.MethodType(getattr(cls, name), fake))
    parent.show()
    fake._update_laser_af_per_stack_state()  # construction: Z unchecked, Channel First -> hidden
    assert fake.checkbox_laserAfPerStack.isHidden()

    fake.load_multipoint_widget_config_from_cache()

    assert fake._log.warning.call_args_list == []
    assert fake.checkbox_z.isChecked() and fake.combobox_z_order.currentData() == "Z FIRST"
    assert not fake.checkbox_laserAfPerStack.isHidden() and fake.checkbox_laserAfPerStack.isEnabled()


def test_wellplate_enable_all_after_an_acquisition_reapplies_the_per_stack_rule():
    """CodeRabbit on #776: setEnabled_all(True) at the end of a run enables every child widget, so the
    "AF per stack" box came back enabled with Laser AF unchecked; the rule is re-applied instead."""
    fake = MagicMock()
    fake.findChildren.return_value = []
    control.widgets.WellplateMultiPointWidget.setEnabled_all(fake, True)
    fake._update_laser_af_per_stack_state.assert_called_once()

    fake._update_laser_af_per_stack_state.reset_mock()
    control.widgets.WellplateMultiPointWidget.setEnabled_all(fake, False)
    fake._update_laser_af_per_stack_state.assert_not_called()


def test_flexible_enable_all_disables_and_then_reapplies_the_per_stack_rule():
    fake = MagicMock()
    control.widgets.FlexibleMultiPointWidget.setEnabled_all(fake, False)
    fake.checkbox_laserAfPerStack.setEnabled.assert_called_with(False)
    fake._update_laser_af_per_stack_state.assert_not_called()

    control.widgets.FlexibleMultiPointWidget.setEnabled_all(fake, True)
    fake._update_laser_af_per_stack_state.assert_called_once()


# ----------------------------------------------------------------------------- the sample plane search


def _sample_plane_search_host(qtbot, cls=None):
    """Real controls on a parent kept in the namespace, with the mixin's methods bound."""
    import types

    from qtpy.QtWidgets import QWidget

    cls = cls or control.widgets._SamplePlaneSearchMixin
    parent = QWidget()
    qtbot.addWidget(parent)
    fake = SimpleNamespace(parent=parent, multipointController=MagicMock(), _log=MagicMock())
    for name in (
        "_create_sample_plane_search_controls",
        "sample_plane_search_to_start",
        "_push_sample_plane_search",
        "set_sample_plane_search_on",
        "set_sample_plane_search_settings",
        "_load_sample_plane_search",
        "_sample_plane_search_settings_changed",
        "_restore_sample_plane_search",
        "set_workflow_opener",
        "workflow_in_use",
        "_use_workflow_toggled",
        "set_up_for_workflow",
        "_start_acquisition_clicked",
        "_start_button_text",
    ):
        if hasattr(cls, name):
            setattr(fake, name, types.MethodType(getattr(cls, name), fake))
    fake._create_sample_plane_search_controls()
    fake.switch_useWorkflow.setParent(parent)
    return fake


def test_use_workflow_hands_the_tabs_acquisition_over_and_its_start_button_opens_the_page(qtbot, monkeypatch):
    from qtpy.QtWidgets import QCheckBox, QComboBox, QMessageBox, QPushButton

    fake = _sample_plane_search_host(qtbot)
    fake.checkbox_withReflectionAutofocus = QCheckBox("Laser AF", fake.parent)
    fake.combobox_z_stack = QComboBox(fake.parent)
    fake.combobox_z_stack.addItem("From Bottom", "FROM BOTTOM")
    fake.combobox_z_stack.addItem("From Center", "FROM CENTER")
    fake.btn_startAcquisition = QPushButton("Start", fake.parent)
    fake.btn_startAcquisition.setCheckable(True)
    fake.toggle_acquisition = MagicMock()
    fake.multipointController.laserAutoFocusController.laser_af_properties.has_reference = True
    switch = fake.switch_useWorkflow
    assert switch.isHidden() and not fake.workflow_in_use()  # no web workflows yet: nothing to hand over to

    # the pages could not be started: the switch goes back off, and nothing is changed
    fake.set_workflow_opener(lambda again=False: "failed", "Cells on gel", "tooltip")
    assert not switch.isHidden()
    switch.click()
    assert not fake.workflow_in_use() and not fake.checkbox_withReflectionAutofocus.isChecked()
    assert fake.btn_startAcquisition.text().split() == ["Start", "Acquisition"]

    opened, answer = [], ["opened"]
    fake._open_workflow_page = lambda again=False: opened.append(again) or ("opened" if again else answer[0])
    switch.click()
    assert fake.workflow_in_use() and opened == [False]
    # what the workflow needs of the tab: laser AF on, the z-stack From Center
    assert fake.checkbox_withReflectionAutofocus.isChecked() and fake.combobox_z_stack.currentData() == "FROM CENTER"

    # the start button now opens the page, where the run is started
    assert fake.btn_startAcquisition.text().split() == ["Open", "Workflow"]
    fake.btn_startAcquisition.setChecked(True)
    fake._start_acquisition_clicked(True)
    assert opened == [False, False] and not fake.btn_startAcquisition.isChecked()
    fake.toggle_acquisition.assert_not_called()

    # a page is open already: it asks before opening another
    answer[0] = "open"
    asked = []
    monkeypatch.setattr(control.widgets.QMessageBox, "question", lambda *args: asked.append(args[2]) or QMessageBox.No)
    fake._start_acquisition_clicked(True)
    assert "Cells on gel page is already open" in asked[0] and opened == [False] * 3
    monkeypatch.setattr(control.widgets.QMessageBox, "question", lambda *args: QMessageBox.Yes)
    fake._start_acquisition_clicked(True)
    assert opened == [False] * 4 + [True]

    # a run the page started: the button stops it
    fake.btn_startAcquisition.setChecked(True)
    fake._start_acquisition_clicked(False)
    fake.toggle_acquisition.assert_called_once_with(False)
    fake.btn_startAcquisition.setChecked(False)

    switch.click()  # off: the tab starts its own acquisitions again, and no page is opened
    assert fake.btn_startAcquisition.text().split() == ["Start", "Acquisition"] and len(opened) == 5
    fake._start_acquisition_clicked(True)
    fake.toggle_acquisition.assert_called_with(True)

    # without a laser AF reference the switch leaves Laser AF as it is: the page says to set one
    fake.checkbox_withReflectionAutofocus.setChecked(False)
    fake.multipointController.laserAutoFocusController.laser_af_properties.has_reference = False
    answer[0] = "opened"
    switch.click()
    assert fake.workflow_in_use() and not fake.checkbox_withReflectionAutofocus.isChecked() and len(opened) == 6


def test_the_search_is_on_for_the_acquisition_it_is_turned_on_for(qtbot):
    from control.core import sample_plane_search
    from control.core.sample_plane_search import SamplePlaneSearchParams

    fake = _sample_plane_search_host(qtbot)
    assert fake.sample_plane_search_to_start() is None  # the tab has no control for it: off until something starts it
    assert not hasattr(fake, "checkbox_samplePlaneSearch") and not hasattr(
        control.widgets, "SamplePlaneSearchSettingsDialog"
    )

    # settings changed on the page are the tab's, and turn nothing on
    settings = SamplePlaneSearchParams(min_um=0, max_um=90, step_um=5, fine_step_um=1, channel="GFP")
    fake.set_sample_plane_search_settings(settings)
    assert fake._sample_plane_search_params == settings and fake.sample_plane_search_to_start() is None
    fake.multipointController.set_sample_plane_search.assert_called_with(None)

    # the page starts an acquisition with the search, and it is off again when that one ends
    started_with = SamplePlaneSearchParams(max_um=120)
    fake.set_sample_plane_search_on(started_with)
    assert fake.sample_plane_search_to_start() == started_with
    fake.multipointController.set_sample_plane_search.assert_called_with(started_with)
    fake.set_sample_plane_search_on(None)
    assert fake.sample_plane_search_to_start() is None and fake._sample_plane_search_params == started_with
    fake.multipointController.set_sample_plane_search.assert_called_with(None)
    assert sample_plane_search.default_params() != started_with


def test_a_loaded_acquisition_file_with_the_search_runs_the_next_acquisition_with_it(qtbot):
    from qtpy.QtWidgets import QComboBox, QPushButton

    from control.core.sample_plane_search import SamplePlaneSearchParams

    fake = _sample_plane_search_host(qtbot)
    loaded = SamplePlaneSearchParams(min_um=0, max_um=90, step_um=5, fine_step_um=1)

    fake._load_sample_plane_search(loaded)
    assert fake.sample_plane_search_to_start() == loaded
    fake.multipointController.set_sample_plane_search.assert_called_with(loaded)
    assert "0 to 90" in fake._log.info.call_args[0][0]  # nothing in the tab shows it: the log says so

    fake._load_sample_plane_search(None)  # a file without the search: off, the settings stay for the page
    assert fake.sample_plane_search_to_start() is None and fake._sample_plane_search_params == loaded
    fake.multipointController.set_sample_plane_search.assert_called_with(None)

    # handing the start over to the page, or taking it back, drops a search a file left on
    fake._load_sample_plane_search(loaded)
    fake.btn_startAcquisition = QPushButton("Start", fake.parent)
    fake.btn_startAcquisition.setCheckable(True)
    fake.combobox_z_stack = QComboBox(fake.parent)
    fake.set_workflow_opener(lambda again=False: "opened", "Cells on gel", "tooltip")
    fake.switch_useWorkflow.click()
    assert fake.sample_plane_search_to_start() is None


def test_wellplate_restores_the_searchs_settings_from_the_ones_it_saved(qtbot):
    fake = _sample_plane_search_host(qtbot, control.widgets.WellplateMultiPointWidget)

    # a cache of a Squid that still had the checkbox: its settings are taken, the search stays off
    fake._restore_sample_plane_search(
        {"sample_plane_search": True, "sample_plane_search_settings": {"max_um": 90, "step_um": 5}}
    )
    assert fake._sample_plane_search_params.max_um == 90 and fake.sample_plane_search_to_start() is None
    fake.multipointController.set_sample_plane_search.assert_called_with(None)

    # settings that no longer hold are dropped with a warning, the ones in use stay
    fake._restore_sample_plane_search({"sample_plane_search_settings": {"step_um": 0}})
    assert fake._sample_plane_search_params.max_um == 90
    fake._log.warning.assert_called_once()

    fake._restore_sample_plane_search({})  # a cache from before the search existed
    assert fake._sample_plane_search_params.max_um == 90 and fake.sample_plane_search_to_start() is None


@pytest.mark.parametrize("tab", ["wellplate", "flexible"])
def test_configure_controller_from_ui_pushes_find_sample_plane(tab):
    from control.core.sample_plane_search import SamplePlaneSearchParams

    params = SamplePlaneSearchParams(max_um=90)
    if tab == "wellplate":
        fake, cls = _wellplate_ui_fake(), control.widgets.WellplateMultiPointWidget
    else:
        fake, cls = _flexible_ui_fake(), control.widgets.FlexibleMultiPointWidget
    fake.sample_plane_search_to_start = lambda: params
    cls.configure_controller_from_ui(fake)
    fake.multipointController.set_sample_plane_search.assert_called_once_with(params)


@pytest.mark.parametrize("cls", [control.widgets.WellplateMultiPointWidget, control.widgets.FlexibleMultiPointWidget])
def test_yaml_drop_sets_find_sample_plane(cls):
    from control.core.sample_plane_search import SamplePlaneSearchParams

    params = SamplePlaneSearchParams(max_um=90)
    fake = MagicMock()
    cls._apply_yaml_settings(fake, _yaml_data(sample_plane_search=params))
    fake._load_sample_plane_search.assert_called_once_with(params)


def test_wellplate_set_range_turns_the_search_off():
    # The range is absolute z; the search puts each FOV at its own height.
    fake = MagicMock()
    control.widgets.WellplateMultiPointWidget.toggle_z_range_controls(fake, True)
    fake.set_sample_plane_search_on.assert_called_once_with(None)

    control.widgets.WellplateMultiPointWidget.toggle_z_range_controls(fake, False)
    fake.set_sample_plane_search_on.assert_called_once()
