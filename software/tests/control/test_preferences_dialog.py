import errno
import glob
import io
import os
import sys
import tempfile
from configparser import ConfigParser
from unittest.mock import patch, MagicMock

import pytest
from qtpy.QtCore import Qt
from qtpy.QtWidgets import QDialog, QMessageBox

import control.widgets
import squid.exceptions


def select_file_saving_option(dialog, option_name):
    """Choose a File Saving Format by the FileSavingOption name the config stores, not by its label."""
    index = dialog.file_saving_combo.findData(option_name)
    assert index >= 0, f"no {option_name} item"
    dialog.file_saving_combo.setCurrentIndex(index)


@pytest.fixture
def sample_config():
    """Create a sample config with test values."""
    config = ConfigParser()
    config.add_section("GENERAL")
    config.set("GENERAL", "file_saving_option", "OME_TIFF")
    config.set("GENERAL", "default_saving_path", "/test/path")
    config.set("GENERAL", "multipoint_autofocus_channel", "BF LED matrix full")
    config.set("GENERAL", "enable_flexible_multipoint", "True")
    config.set("GENERAL", "max_velocity_x_mm", "30.0")
    config.set("GENERAL", "enable_tracking", "false")

    config.add_section("CAMERA_CONFIG")
    config.set("CAMERA_CONFIG", "binning_factor_default", "2")
    config.set("CAMERA_CONFIG", "flip_image", "None")
    config.set("CAMERA_CONFIG", "temperature_default", "20")
    config.set("CAMERA_CONFIG", "roi_width_default", "None")

    config.add_section("AF")
    config.set("AF", "stop_threshold", "0.85")
    config.set("AF", "crop_width", "800")

    config.add_section("SOFTWARE_POS_LIMIT")
    config.set("SOFTWARE_POS_LIMIT", "x_positive", "115.0")

    config.add_section("TRACKING")
    config.set("TRACKING", "default_tracker", "csrt")
    config.set("TRACKING", "search_area_ratio", "10")

    config.add_section("VIEWS")
    config.set("VIEWS", "save_downsampled_overview", "true")
    config.set("VIEWS", "save_downsampled_well_images", "false")
    config.set("VIEWS", "display_mosaic_view", "true")
    config.set("VIEWS", "mosaic_view_target_pixel_size_um", "2.0")

    return config


@pytest.fixture
def temp_config_file(sample_config):
    """Create a temporary config file."""
    fd, filepath = tempfile.mkstemp(suffix=".ini")
    os.close(fd)
    with open(filepath, "w") as f:
        sample_config.write(f)
    yield filepath
    if os.path.exists(filepath):
        os.remove(filepath)


# NOTE: This fixture was added to support RAM usage diagnostics via MCP.
# It may be modified or removed if the control._def/config architecture changes.
# See PR #424 for context on why Views settings read from control._def.
@pytest.fixture
def sync_def_with_config(sample_config):
    """Sync control._def module variables with sample_config values.

    This mimics app startup behavior where config file is loaded and control._def
    variables are set. Since Views tab now reads from control._def (for MCP support),
    tests that expect config values need control._def to be synchronized first.
    """
    import control._def

    # Store original values
    originals = {
        "SAVE_DOWNSAMPLED_OVERVIEW": control._def.SAVE_DOWNSAMPLED_OVERVIEW,
        "SAVE_DOWNSAMPLED_WELL_IMAGES": control._def.SAVE_DOWNSAMPLED_WELL_IMAGES,
        "USE_NAPARI_FOR_MOSAIC_DISPLAY": control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY,
        "MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM": control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM,
    }

    # Sync control._def with sample_config (mimics app startup)
    control._def.SAVE_DOWNSAMPLED_OVERVIEW = sample_config.get("VIEWS", "save_downsampled_overview").lower() in (
        "true",
        "1",
        "yes",
    )
    control._def.SAVE_DOWNSAMPLED_WELL_IMAGES = sample_config.get("VIEWS", "save_downsampled_well_images").lower() in (
        "true",
        "1",
        "yes",
    )
    control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY = sample_config.get("VIEWS", "display_mosaic_view").lower() in (
        "true",
        "1",
        "yes",
    )
    control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM = float(
        sample_config.get("VIEWS", "mosaic_view_target_pixel_size_um")
    )

    yield

    # Restore original values
    control._def.SAVE_DOWNSAMPLED_OVERVIEW = originals["SAVE_DOWNSAMPLED_OVERVIEW"]
    control._def.SAVE_DOWNSAMPLED_WELL_IMAGES = originals["SAVE_DOWNSAMPLED_WELL_IMAGES"]
    control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY = originals["USE_NAPARI_FOR_MOSAIC_DISPLAY"]
    control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM = originals["MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM"]


@pytest.fixture
def preferences_dialog(qtbot, sample_config, temp_config_file, sync_def_with_config):
    """Create a PreferencesDialog instance for testing.

    Uses sync_def_with_config to ensure _def matches sample_config,
    mimicking app startup behavior.
    """
    dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
    qtbot.addWidget(dialog)
    return dialog


class TestConfigHelpers:
    """Test config value retrieval helper methods."""

    def test_get_config_value_existing(self, preferences_dialog):
        result = preferences_dialog._get_config_value("GENERAL", "file_saving_option", "default")
        assert result == "OME_TIFF"

    def test_get_config_value_missing_option(self, preferences_dialog):
        result = preferences_dialog._get_config_value("GENERAL", "nonexistent", "default_value")
        assert result == "default_value"

    def test_get_config_value_missing_section(self, preferences_dialog):
        result = preferences_dialog._get_config_value("NONEXISTENT", "option", "default_value")
        assert result == "default_value"

    def test_get_config_bool_true_lowercase(self, preferences_dialog):
        preferences_dialog.config.set("GENERAL", "test_bool", "true")
        result = preferences_dialog._get_config_bool("GENERAL", "test_bool", False)
        assert result is True

    def test_get_config_bool_true_capitalized(self, preferences_dialog):
        preferences_dialog.config.set("GENERAL", "test_bool", "True")
        result = preferences_dialog._get_config_bool("GENERAL", "test_bool", False)
        assert result is True

    def test_get_config_bool_one(self, preferences_dialog):
        preferences_dialog.config.set("GENERAL", "test_bool", "1")
        result = preferences_dialog._get_config_bool("GENERAL", "test_bool", False)
        assert result is True

    def test_get_config_bool_yes(self, preferences_dialog):
        preferences_dialog.config.set("GENERAL", "test_bool", "yes")
        result = preferences_dialog._get_config_bool("GENERAL", "test_bool", False)
        assert result is True

    def test_get_config_bool_false(self, preferences_dialog):
        result = preferences_dialog._get_config_bool("GENERAL", "enable_tracking", True)
        assert result is False

    def test_get_config_bool_missing(self, preferences_dialog):
        result = preferences_dialog._get_config_bool("GENERAL", "nonexistent", True)
        assert result is True

    def test_get_config_int_valid(self, preferences_dialog):
        result = preferences_dialog._get_config_int("CAMERA_CONFIG", "binning_factor_default", 1)
        assert result == 2

    def test_get_config_int_invalid(self, preferences_dialog):
        preferences_dialog.config.set("GENERAL", "bad_int", "not_a_number")
        result = preferences_dialog._get_config_int("GENERAL", "bad_int", 99)
        assert result == 99

    def test_get_config_int_missing(self, preferences_dialog):
        result = preferences_dialog._get_config_int("GENERAL", "nonexistent", 42)
        assert result == 42

    def test_get_config_float_valid(self, preferences_dialog):
        result = preferences_dialog._get_config_float("AF", "stop_threshold", 0.5)
        assert result == 0.85

    def test_get_config_float_invalid(self, preferences_dialog):
        preferences_dialog.config.set("GENERAL", "bad_float", "not_a_float")
        result = preferences_dialog._get_config_float("GENERAL", "bad_float", 1.5)
        assert result == 1.5

    def test_get_config_float_missing(self, preferences_dialog):
        result = preferences_dialog._get_config_float("GENERAL", "nonexistent", 3.14)
        assert result == 3.14


class TestIniValuesWithInlineComments:
    """The running software reads the ini with control._def.conf_attribute_reader, which strips an inline comment.
    The dialog has to read the same text the same way: a value it misreads is shown as something the machine is not
    running, and is written back as that the next time ANY setting is saved."""

    def _dialog(self, qtbot, config, path):
        dialog = control.widgets.PreferencesDialog(config, path)
        qtbot.addWidget(dialog)
        return dialog

    def test_the_helpers_read_a_commented_value_as_the_application_does(self, qtbot, sample_config, temp_config_file):
        import control._def

        sample_config.set("GENERAL", "max_velocity_x_mm", "30.0  # mm/s, this stage")
        sample_config.set("CAMERA_CONFIG", "binning_factor_default", "2\t# 2x2")
        sample_config.set("GENERAL", "enable_flexible_multipoint", "True  # needed for the plate workflow")
        sample_config.set("GENERAL", "enable_tracking", "false # off")
        sample_config.set("GENERAL", "file_saving_option", "OME_TIFF  # not zarr yet")
        sample_config.set("CAMERA_CONFIG", "flip_image", "None  # no flip")
        dialog = self._dialog(qtbot, sample_config, temp_config_file)
        assert dialog._get_config_float("GENERAL", "max_velocity_x_mm", 1.0) == 30.0
        assert dialog._get_config_int("CAMERA_CONFIG", "binning_factor_default", 1) == 2
        assert dialog._get_config_bool("GENERAL", "enable_flexible_multipoint", False) is True
        assert dialog._get_config_bool("GENERAL", "enable_tracking", True) is False
        assert dialog._get_config_value("GENERAL", "file_saving_option", "") == "OME_TIFF"
        assert dialog._get_config_value("CAMERA_CONFIG", "flip_image", "") == "None"
        for section, option in (("GENERAL", "max_velocity_x_mm"), ("CAMERA_CONFIG", "binning_factor_default")):
            raw = sample_config.get(section, option)
            assert dialog._get_config_float(section, option, -1.0) == float(control._def.conf_attribute_reader(raw))

    def test_text_that_only_looks_like_a_comment_is_kept(self, qtbot, sample_config, temp_config_file):
        sample_config.set("GENERAL", "default_saving_path", "/data/run#3")
        dialog = self._dialog(qtbot, sample_config, temp_config_file)
        assert dialog._get_config_value("GENERAL", "default_saving_path", "") == "/data/run#3"

    def test_the_rows_show_the_commented_values_and_list_no_change(self, qtbot, sample_config, temp_config_file):
        sample_config.set("CAMERA_CONFIG", "binning_factor_default", "2  # 2x2")
        sample_config.set("GENERAL", "enable_flexible_multipoint", "True  # plate workflow")
        sample_config.set("GENERAL", "file_saving_option", "OME_TIFF  # not zarr yet")
        dialog = self._dialog(qtbot, sample_config, temp_config_file)
        assert dialog.binning_spinbox.value() == 2
        assert dialog.flexible_multipoint_checkbox.isChecked()
        assert dialog.file_saving_combo.currentData() == "OME_TIFF"

    def test_saving_does_not_reset_a_commented_value_to_the_default(self, qtbot, sample_config, temp_config_file):
        import control._def

        # binning 4 with a comment: the old reader saw "4  # ..." as not-an-int, showed the default 2, and wrote 2
        sample_config.set("CAMERA_CONFIG", "binning_factor_default", "4  # this camera")
        sample_config.set("GENERAL", "enable_flexible_multipoint", "False  # not on this machine")
        dialog = self._dialog(qtbot, sample_config, temp_config_file)
        assert dialog._apply_settings()
        saved = ConfigParser()
        saved.read(temp_config_file)
        assert control._def.conf_attribute_reader(saved.get("CAMERA_CONFIG", "binning_factor_default")) == 4
        assert control._def.conf_attribute_reader(saved.get("GENERAL", "enable_flexible_multipoint")) is False

    @pytest.mark.parametrize(
        "ini_text, meaning",
        [
            ('"C:/data/run #3"', "C:/data/run #3"),  # review of d250c61a: became C:/data/run after any save
            (r'"C:\\data\\run #3"', r"C:\data\run #3"),  # backslashes survive the JSON quoting
            ("/data/run#3", "/data/run#3"),  # no whitespace before the #: never a comment, never quoted
            ("/test/path", "/test/path"),
            ('"2024"', "2024"),  # a folder named like a number stays text
        ],
    )
    def test_free_text_means_the_same_after_a_save(self, qtbot, sample_config, temp_config_file, ini_text, meaning):
        import control._def

        sample_config.set("GENERAL", "default_saving_path", ini_text)
        assert control._def.conf_attribute_reader(ini_text) == meaning  # what the application runs with
        dialog = self._dialog(qtbot, sample_config, temp_config_file)
        assert dialog.saving_path_edit.text() == meaning
        dialog.binning_spinbox.setValue(3)  # the operator changes an UNRELATED setting
        assert not [c for c in dialog._get_changes() if "Saving Path" in c[0]]
        assert dialog._apply_settings()
        saved = ConfigParser()
        saved.read(temp_config_file)
        assert control._def.conf_attribute_reader(saved.get("GENERAL", "default_saving_path")) == meaning

    def test_ordinary_text_is_written_unchanged(self, qtbot, sample_config, temp_config_file):
        dialog = self._dialog(qtbot, sample_config, temp_config_file)
        assert dialog._ini_text("/test/path") == "/test/path"
        assert dialog._ini_text("BF LED matrix full") == "BF LED matrix full"
        assert dialog._ini_text("/data/run#3") == "/data/run#3"
        assert dialog._ini_text("C:/data/run #3") == '"C:/data/run #3"'
        assert dialog._ini_text("") == ""

    def test_a_missing_key_and_an_unreadable_value_still_give_the_default(self, qtbot, sample_config, temp_config_file):
        sample_config.set("CAMERA_CONFIG", "binning_factor_default", "two")
        dialog = self._dialog(qtbot, sample_config, temp_config_file)
        assert dialog._get_config_int("CAMERA_CONFIG", "binning_factor_default", 3) == 3
        assert dialog._get_config_int("CAMERA_CONFIG", "no_such_key", 3) == 3
        assert dialog._get_config_float("NO_SECTION", "x", 1.5) == 1.5
        assert dialog._get_config_bool("GENERAL", "no_such_key", True) is True
        assert dialog._get_config_int("CAMERA_CONFIG", "temperature_default", 0) == 20


class TestFloatsEqual:
    """Test floating-point comparison helper."""

    def test_equal_values(self, preferences_dialog):
        assert preferences_dialog._floats_equal(1.0, 1.0) is True

    def test_nearly_equal_within_epsilon(self, preferences_dialog):
        assert preferences_dialog._floats_equal(1.0, 1.00005) is True

    def test_different_values(self, preferences_dialog):
        assert preferences_dialog._floats_equal(1.0, 1.001) is False

    def test_custom_epsilon(self, preferences_dialog):
        assert preferences_dialog._floats_equal(1.0, 1.001, epsilon=0.01) is True

    def test_negative_values(self, preferences_dialog):
        assert preferences_dialog._floats_equal(-1.0, -1.00005) is True

    def test_zero(self, preferences_dialog):
        assert preferences_dialog._floats_equal(0.0, 0.00005) is True


class TestEnsureSection:
    """Test section creation helper."""

    def test_ensure_existing_section(self, preferences_dialog):
        preferences_dialog._ensure_section("GENERAL")
        assert preferences_dialog.config.has_section("GENERAL")

    def test_ensure_new_section(self, preferences_dialog):
        assert not preferences_dialog.config.has_section("NEW_SECTION")
        preferences_dialog._ensure_section("NEW_SECTION")
        assert preferences_dialog.config.has_section("NEW_SECTION")


class TestChangeDetection:
    """Test change detection functionality."""

    def test_no_changes(self, preferences_dialog):
        changes = preferences_dialog._get_changes()
        assert len(changes) == 0

    def test_detect_string_change(self, preferences_dialog):
        select_file_saving_option(preferences_dialog, "MULTI_PAGE_TIFF")
        changes = preferences_dialog._get_changes()
        assert any(c[0] == "File Saving Format" for c in changes)

    def test_detect_bool_change(self, preferences_dialog):
        current = preferences_dialog.flexible_multipoint_checkbox.isChecked()
        preferences_dialog.flexible_multipoint_checkbox.setChecked(not current)
        changes = preferences_dialog._get_changes()
        assert any(c[0] == "Enable Flexible Multipoint *" for c in changes)

    def test_a_tab_that_is_built_at_start_asks_for_a_restart(self, preferences_dialog):
        # The Flexible Multipoint and Tracking tabs are made once, when the window is built. Without the
        # restart offer the change does nothing and the dialog does not say why.
        for checkbox in (preferences_dialog.flexible_multipoint_checkbox, preferences_dialog.enable_tracking_checkbox):
            checkbox.setChecked(not checkbox.isChecked())

        needs_restart = {change[0]: change[3] for change in preferences_dialog._get_changes()}

        assert needs_restart == {"Enable Flexible Multipoint *": True, "Enable Tracking *": True}

    def test_an_led_factor_above_one_in_the_config_is_kept_when_preferences_are_saved(
        self, qtbot, sample_config, temp_config_file, sync_def_with_config, monkeypatch
    ):
        # configuration_squid_6060.ini ships a red factor of 1.8. A control limited to 1.0 showed 1.0, and any
        # Save then wrote 1.0.
        sample_config.set("GENERAL", "led_matrix_r_factor", "1.8")
        monkeypatch.setattr(control._def, "LED_MATRIX_R_FACTOR", 1.8)
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        assert dialog.led_r_factor.value() == pytest.approx(1.8)
        assert not [change for change in dialog._get_changes() if "LED Matrix" in change[0]]
        dialog._apply_live_settings()
        assert control._def.LED_MATRIX_R_FACTOR == pytest.approx(1.8)

    def test_every_tab_that_marks_a_setting_with_an_asterisk_says_what_it_means(self, preferences_dialog):
        from qtpy.QtWidgets import QLabel

        tabs = preferences_dialog.tab_widget
        for index in range(tabs.count()):
            texts = [label.text() for label in tabs.widget(index).findChildren(QLabel)]
            if any(text.endswith("*:") for text in texts):
                assert "* Requires software restart to take effect" in texts, tabs.tabText(index)

    def test_detect_int_change(self, preferences_dialog):
        preferences_dialog.binning_spinbox.setValue(4)
        changes = preferences_dialog._get_changes()
        assert any(c[0] == "Default Binning Factor" for c in changes)

    def test_detect_float_change(self, preferences_dialog):
        preferences_dialog.max_vel_x.setValue(50.0)
        changes = preferences_dialog._get_changes()
        assert any(c[0] == "Max Velocity X" for c in changes)

    def test_change_includes_restart_flag(self, preferences_dialog):
        preferences_dialog.binning_spinbox.setValue(4)
        changes = preferences_dialog._get_changes()
        binning_change = next(c for c in changes if c[0] == "Default Binning Factor")
        assert binning_change[3] is True  # requires_restart

    def test_live_setting_no_restart(self, preferences_dialog):
        select_file_saving_option(preferences_dialog, "MULTI_PAGE_TIFF")
        changes = preferences_dialog._get_changes()
        file_change = next(c for c in changes if c[0] == "File Saving Format")
        assert file_change[3] is False  # does not require restart

    def test_detect_views_generate_downsampled_change(self, preferences_dialog):
        current = preferences_dialog.save_downsampled_checkbox.isChecked()
        preferences_dialog.save_downsampled_checkbox.setChecked(not current)
        changes = preferences_dialog._get_changes()
        assert any(c[0] == "Save Downsampled Well Images" for c in changes)

    def test_detect_views_mosaic_pixel_size_change(self, preferences_dialog):
        preferences_dialog.mosaic_pixel_size_spinbox.setValue(5.0)
        changes = preferences_dialog._get_changes()
        assert any(c[0] == "Mosaic Target Pixel Size" for c in changes)

    def test_generate_downsampled_does_not_require_restart(self, preferences_dialog):
        """Verify 'Save Downsampled Well Images' doesn't require restart.

        Note: Display Plate View and Display Mosaic View DO require restart
        since they affect tab creation at startup.
        """
        preferences_dialog.save_downsampled_checkbox.setChecked(True)
        changes = preferences_dialog._get_changes()
        views_change = next(c for c in changes if c[0] == "Save Downsampled Well Images")
        assert views_change[3] is False  # does not require restart


class TestApplySettings:
    """Test settings application."""

    def test_apply_settings_saves_to_file(self, preferences_dialog, temp_config_file):
        select_file_saving_option(preferences_dialog, "INDIVIDUAL_IMAGES")
        preferences_dialog._apply_settings()

        # Read back the file
        saved_config = ConfigParser()
        saved_config.read(temp_config_file)
        assert saved_config.get("GENERAL", "file_saving_option") == "INDIVIDUAL_IMAGES"

    def test_apply_settings_creates_missing_sections(self, qtbot, temp_config_file):
        # Create config without TRACKING section
        config = ConfigParser()
        config.add_section("GENERAL")
        config.set("GENERAL", "file_saving_option", "OME_TIFF")
        with open(temp_config_file, "w") as f:
            config.write(f)

        dialog = control.widgets.PreferencesDialog(config, temp_config_file)
        qtbot.addWidget(dialog)
        dialog._apply_settings()

        # Verify TRACKING section was created
        saved_config = ConfigParser()
        saved_config.read(temp_config_file)
        assert saved_config.has_section("TRACKING")

    @pytest.mark.skipif(sys.platform == "win32", reason="chmod doesn't reliably prevent writes on Windows")
    def test_apply_settings_handles_read_only_file(self, preferences_dialog, temp_config_file):
        os.chmod(temp_config_file, 0o444)
        try:
            # Should not raise, but show error dialog (which we mock to avoid blocking)
            with patch.object(QMessageBox, "warning") as mock_warning:
                preferences_dialog._apply_settings()
                mock_warning.assert_called_once()
        finally:
            os.chmod(temp_config_file, 0o644)

    def test_a_write_that_fails_part_way_leaves_the_file_as_it_was(
        self, preferences_dialog, temp_config_file, monkeypatch
    ):
        with open(temp_config_file) as f:
            before = f.read()
        write = ConfigParser.write

        def disk_full_part_way(config, fp, *args, **kwargs):
            if isinstance(fp, io.StringIO):  # the dialog's copy of the config, kept in case the save fails
                return write(config, fp, *args, **kwargs)
            fp.write("[GENERAL]\n")
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(ConfigParser, "write", disk_full_part_way)
        select_file_saving_option(preferences_dialog, "INDIVIDUAL_IMAGES")
        with patch.object(QMessageBox, "warning") as mock_warning:
            assert not preferences_dialog._apply_settings()
        mock_warning.assert_called_once()
        with open(temp_config_file) as f:
            assert f.read() == before
        assert not glob.glob(glob.escape(temp_config_file) + ".*.tmp")

    def test_apply_settings_emits_signal(self, qtbot, preferences_dialog):
        """Verify signal_config_changed is emitted when settings are saved."""
        with qtbot.waitSignal(preferences_dialog.signal_config_changed, timeout=1000):
            preferences_dialog._apply_settings()


class TestSaveAndCloseWorkflow:
    """Test the complete save workflow via _save_and_close method."""

    def test_save_and_close_no_changes(self, qtbot, preferences_dialog):
        """When no changes, should close silently without dialog."""
        preferences_dialog.accept = MagicMock()
        preferences_dialog._save_and_close()
        preferences_dialog.accept.assert_called_once()

    def test_save_and_close_single_change_no_restart(self, qtbot, preferences_dialog, temp_config_file):
        """Single change that doesn't require restart should save silently."""
        select_file_saving_option(preferences_dialog, "MULTI_PAGE_TIFF")

        # Mock accept to track if dialog closes
        preferences_dialog.accept = MagicMock()
        preferences_dialog._save_and_close()

        # Should save and close without showing restart message
        preferences_dialog.accept.assert_called_once()

        # Verify saved
        saved_config = ConfigParser()
        saved_config.read(temp_config_file)
        assert saved_config.get("GENERAL", "file_saving_option") == "MULTI_PAGE_TIFF"

    def test_a_failed_write_keeps_the_change_pending_for_the_next_save(
        self, qtbot, preferences_dialog, temp_config_file, tmp_path
    ):
        """The config is left as it was, so the change is still pending and Save tries again."""
        select_file_saving_option(preferences_dialog, "MULTI_PAGE_TIFF")
        preferences_dialog.config_filepath = str(tmp_path)  # a directory: opening it for writing raises OSError
        preferences_dialog.accept = MagicMock()
        with patch.object(QMessageBox, "warning") as mock_warning:
            preferences_dialog._save_and_close()
            preferences_dialog._save_and_close()  # Save again: tried again, not closed as if nothing changed
        assert mock_warning.call_count == 2
        preferences_dialog.accept.assert_not_called()
        assert preferences_dialog.config.get("GENERAL", "file_saving_option") == "OME_TIFF"
        preferences_dialog.config_filepath = temp_config_file
        preferences_dialog._save_and_close()
        preferences_dialog.accept.assert_called_once()
        saved_config = ConfigParser()
        saved_config.read(temp_config_file)
        assert saved_config.get("GENERAL", "file_saving_option") == "MULTI_PAGE_TIFF"

    def test_save_and_close_single_change_requires_restart(self, qtbot, preferences_dialog, temp_config_file):
        """Single change requiring restart should show restart offer dialog."""
        preferences_dialog.binning_spinbox.setValue(4)

        # Mock the restart offer dialog method
        with patch.object(preferences_dialog, "_offer_restart_dialog") as mock_restart_dialog:
            preferences_dialog.accept = MagicMock()
            preferences_dialog._save_and_close()

            # Should offer restart dialog
            mock_restart_dialog.assert_called_once()
            preferences_dialog.accept.assert_called_once()

    def test_save_and_close_multiple_changes_accepted(self, qtbot, preferences_dialog, temp_config_file):
        """Multiple changes should show confirmation dialog."""
        select_file_saving_option(preferences_dialog, "MULTI_PAGE_TIFF")
        preferences_dialog.binning_spinbox.setValue(4)

        # Mock the confirmation dialog to return Accepted
        with patch("qtpy.QtWidgets.QDialog.exec_", return_value=True):
            preferences_dialog.accept = MagicMock()
            preferences_dialog._save_and_close()

            # Should save and close
            preferences_dialog.accept.assert_called_once()

            # Verify both changes saved
            saved_config = ConfigParser()
            saved_config.read(temp_config_file)
            assert saved_config.get("GENERAL", "file_saving_option") == "MULTI_PAGE_TIFF"
            assert saved_config.get("CAMERA_CONFIG", "binning_factor_default") == "4"

    def test_save_and_close_multiple_changes_cancelled(self, qtbot, preferences_dialog, temp_config_file):
        """When user cancels confirmation dialog, settings should not be saved."""
        select_file_saving_option(preferences_dialog, "MULTI_PAGE_TIFF")
        preferences_dialog.binning_spinbox.setValue(4)

        # Mock the confirmation dialog to return Rejected (cancelled)
        with patch("qtpy.QtWidgets.QDialog.exec_", return_value=False):
            preferences_dialog.accept = MagicMock()
            preferences_dialog._save_and_close()

            # Should NOT save or close
            preferences_dialog.accept.assert_not_called()

            # Verify original values preserved in file
            saved_config = ConfigParser()
            saved_config.read(temp_config_file)
            assert saved_config.get("GENERAL", "file_saving_option") == "OME_TIFF"
            assert saved_config.get("CAMERA_CONFIG", "binning_factor_default") == "2"

    @pytest.mark.parametrize(
        "checkbox, ini_key",
        [
            ("hardware_trigger_global_reset_checkbox", "hardware_trigger_global_reset"),
            ("camera_trigger_ready_output_checkbox", "camera_trigger_ready_output"),
        ],
    )
    def test_save_and_close_saves_a_camera_trigger_opt_in_changed_on_its_own(
        self, qtbot, monkeypatch, sample_config, temp_config_file, checkbox, ini_key
    ):
        """Toggling only one of the camera trigger opt-ins is a change: Save writes it and offers the restart."""
        import control._def

        monkeypatch.setattr(control._def, "HARDWARE_TRIGGER_GLOBAL_RESET", False)
        monkeypatch.setattr(control._def, "CAMERA_TRIGGER_READY_OUTPUT", False)
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        getattr(dialog, checkbox).setChecked(True)
        dialog.accept = MagicMock()
        # The live half of Save is not what is tested, and it would leave this dialog's values (the saving
        # path, the limits, ...) in control._def for the tests that run after this one.
        with patch.object(dialog, "_offer_restart_dialog") as mock_restart_dialog, patch.object(
            dialog, "_apply_live_settings"
        ):
            dialog._save_and_close()

        dialog.accept.assert_called_once()
        mock_restart_dialog.assert_called_once()
        saved_config = ConfigParser()
        saved_config.read(temp_config_file)
        assert saved_config.get("GENERAL", ini_key) == "true"

    @pytest.mark.parametrize(
        "checkbox, label",
        [
            ("hardware_sequenced_acquisition_checkbox", "Hardware-Sequenced Acquisition"),
            ("sequencer_camera_ready_line_checkbox", "Sequencer Uses Camera Ready Line"),
        ],
    )
    def test_a_sequencer_opt_in_changed_on_its_own_is_a_change(
        self, qtbot, monkeypatch, sample_config, temp_config_file, checkbox, label
    ):
        """Save writes nothing when it finds no change, so each sequencer opt-in has to count as one (and as
        one that needs a restart, as its row says)."""
        import control._def

        monkeypatch.setattr(control._def, "USE_HARDWARE_SEQUENCED_ACQUISITION", False)
        monkeypatch.setattr(control._def, "SEQUENCER_USE_CAMERA_READY_LINE", False)
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        getattr(dialog, checkbox).setChecked(True)

        assert dialog._get_changes() == [(label, "False", "True", True)]

    def test_the_ready_line_tooltip_names_the_camera_setting_it_needs(self, preferences_dialog):
        """The sequencer refuses the ready line unless the camera's trigger-ready output is on as well; the
        tooltip that asks for the wiring has to ask for that setting too."""
        assert "Camera Trigger Ready Output" in preferences_dialog.sequencer_camera_ready_line_checkbox.toolTip()


class TestUIInitialization:
    """Test UI is properly initialized from config."""

    def test_file_saving_combo_initialized(self, preferences_dialog):
        assert preferences_dialog.file_saving_combo.currentData() == "OME_TIFF"

    def test_saving_path_initialized(self, preferences_dialog):
        assert preferences_dialog.saving_path_edit.text() == "/test/path"

    def test_binning_spinbox_initialized(self, preferences_dialog):
        assert preferences_dialog.binning_spinbox.value() == 2

    def test_temperature_spinbox_initialized(self, preferences_dialog):
        assert preferences_dialog.temperature_spinbox.value() == 20

    def test_max_velocity_initialized(self, preferences_dialog):
        assert preferences_dialog.max_vel_x.value() == 30.0

    def test_af_threshold_initialized(self, preferences_dialog):
        assert preferences_dialog.af_stop_threshold.value() == 0.85


class TestFileSavingLabels:
    """Each format shows a readable label but is still stored by its FileSavingOption name
    (ZARR_V3 shows as "OME-Zarr 0.5"), so existing config files keep working."""

    def test_each_format_shows_a_label_and_keeps_its_stored_name(self, preferences_dialog):
        combo = preferences_dialog.file_saving_combo

        assert [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())] == [
            ("Individual images", "INDIVIDUAL_IMAGES"),
            ("Multi-page TIFF", "MULTI_PAGE_TIFF"),
            ("OME-TIFF", "OME_TIFF"),
            ("OME-Zarr 0.5", "ZARR_V3"),
        ]

    def test_zarr_v3_in_config_is_shown_as_ome_zarr(self, qtbot, sample_config, temp_config_file):
        sample_config.set("GENERAL", "file_saving_option", "ZARR_V3")
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        assert dialog.file_saving_combo.currentText() == "OME-Zarr 0.5"
        assert not [c for c in dialog._get_changes() if c[0] == "File Saving Format"]

    def test_choosing_ome_zarr_saves_and_applies_zarr_v3(self, qtbot, preferences_dialog, temp_config_file):
        import control._def

        original = control._def.FILE_SAVING_OPTION
        try:
            select_file_saving_option(preferences_dialog, "ZARR_V3")
            preferences_dialog.accept = MagicMock()
            preferences_dialog._save_and_close()

            saved = ConfigParser()
            saved.read(temp_config_file)
            assert saved.get("GENERAL", "file_saving_option") == "ZARR_V3"
            assert control._def.FILE_SAVING_OPTION is control._def.FileSavingOption.ZARR_V3
        finally:
            control._def.FILE_SAVING_OPTION = original

    def test_ome_zarr_shows_the_zarr_compression_option(self, preferences_dialog):
        select_file_saving_option(preferences_dialog, "ZARR_V3")

        assert preferences_dialog.zarr_compression_combo.isVisibleTo(preferences_dialog)

    def test_ome_zarr_tooltip_names_the_spec_and_zarr_versions(self, preferences_dialog):
        select_file_saving_option(preferences_dialog, "ZARR_V3")

        assert "OME-Zarr 0.5 (Zarr v3)" in preferences_dialog.file_saving_combo.toolTip()

    def test_tooltip_clears_when_a_tiff_format_is_chosen(self, preferences_dialog):
        select_file_saving_option(preferences_dialog, "ZARR_V3")
        select_file_saving_option(preferences_dialog, "OME_TIFF")

        assert preferences_dialog.file_saving_combo.toolTip() == ""

    def test_tooltip_says_6d_output_is_not_ome_zarr(self, preferences_dialog):
        combo = preferences_dialog.file_saving_combo
        select_file_saving_option(preferences_dialog, "ZARR_V3")

        preferences_dialog.zarr_6d_fov_checkbox.setChecked(True)
        assert "not OME-Zarr" in combo.toolTip()
        assert "not OME-Zarr" in combo.itemData(combo.findData("ZARR_V3"), Qt.ToolTipRole)

        preferences_dialog.zarr_6d_fov_checkbox.setChecked(False)
        assert "not OME-Zarr" not in combo.toolTip()

    def test_change_list_shows_the_labels(self, preferences_dialog):
        select_file_saving_option(preferences_dialog, "ZARR_V3")

        change = next(c for c in preferences_dialog._get_changes() if c[0] == "File Saving Format")
        assert change[1:3] == ("OME-TIFF", "OME-Zarr 0.5")


class TestFileSavingOptionFallback:
    """The file saving format shown must be the one in effect, even with no key in the config.

    No shipped machine config sets file_saving_option, so the fallback has to come from
    control._def.  With a hardcoded fallback the dialog showed a format that wasn't in use, and
    since _apply_settings() always writes file_saving_option, saving any unrelated preference
    persisted that wrong format into the machine config file.
    """

    @pytest.fixture
    def config_without_file_saving_option(self, sample_config):
        sample_config.remove_option("GENERAL", "file_saving_option")
        return sample_config

    def test_combo_falls_back_to_value_in_effect(self, qtbot, config_without_file_saving_option, temp_config_file):
        import control._def

        original = control._def.FILE_SAVING_OPTION
        try:
            control._def.FILE_SAVING_OPTION = control._def.FileSavingOption.MULTI_PAGE_TIFF

            dialog = control.widgets.PreferencesDialog(config_without_file_saving_option, temp_config_file)
            qtbot.addWidget(dialog)

            assert dialog.file_saving_combo.currentData() == "MULTI_PAGE_TIFF"
            assert not dialog._get_changes(), "Untouched dialog must not report a format change"
        finally:
            control._def.FILE_SAVING_OPTION = original

    def test_saving_unrelated_setting_does_not_rewrite_format(
        self, qtbot, config_without_file_saving_option, temp_config_file
    ):
        import control._def

        original = control._def.FILE_SAVING_OPTION
        try:
            control._def.FILE_SAVING_OPTION = control._def.FileSavingOption.INDIVIDUAL_IMAGES

            dialog = control.widgets.PreferencesDialog(config_without_file_saving_option, temp_config_file)
            qtbot.addWidget(dialog)
            dialog.saving_path_edit.setText("/some/other/path")
            assert dialog._apply_settings()

            saved = ConfigParser()
            saved.read(temp_config_file)
            assert saved.get("GENERAL", "file_saving_option") == "INDIVIDUAL_IMAGES"
        finally:
            control._def.FILE_SAVING_OPTION = original

    def test_config_value_still_wins_over_value_in_effect(self, qtbot, sample_config, temp_config_file):
        import control._def

        original = control._def.FILE_SAVING_OPTION
        try:
            control._def.FILE_SAVING_OPTION = control._def.FileSavingOption.ZARR_V3

            # sample_config sets file_saving_option = OME_TIFF, which must win over the fallback.
            dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
            qtbot.addWidget(dialog)

            assert dialog.file_saving_combo.currentData() == "OME_TIFF"
        finally:
            control._def.FILE_SAVING_OPTION = original

    def test_config_value_in_another_case_is_shown_and_not_a_change(self, qtbot, sample_config, temp_config_file):
        """Startup reads file_saving_option ignoring case, so "multi_page_tiff" is the format in effect."""
        sample_config.set("GENERAL", "file_saving_option", "multi_page_tiff")

        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        # With no change listed, the combo box shows this format (whatever label it gives it)
        assert dialog._get_file_saving_option() == "MULTI_PAGE_TIFF"
        assert not [c for c in dialog._get_changes() if c[0] == "File Saving Format"]


class TestViewsTab:
    """Test Views tab functionality."""

    def test_views_tab_exists(self, preferences_dialog):
        tab_names = [preferences_dialog.tab_widget.tabText(i) for i in range(preferences_dialog.tab_widget.count())]
        assert "Views" in tab_names

    def test_save_downsampled_overview_checkbox_initialized(self, preferences_dialog):
        assert preferences_dialog.save_downsampled_overview_checkbox.isChecked() is True

    def test_save_downsampled_checkbox_initialized(self, preferences_dialog):
        assert preferences_dialog.save_downsampled_checkbox.isChecked() is False

    def test_display_mosaic_view_checkbox_initialized(self, preferences_dialog):
        assert preferences_dialog.display_mosaic_view_checkbox.isChecked() is True

    def test_mosaic_pixel_size_initialized(self, preferences_dialog):
        assert preferences_dialog.mosaic_pixel_size_spinbox.value() == 2.0

    def test_views_settings_saved_to_file(self, preferences_dialog, temp_config_file):
        preferences_dialog.save_downsampled_overview_checkbox.setChecked(False)
        preferences_dialog.save_downsampled_checkbox.setChecked(True)
        preferences_dialog.display_mosaic_view_checkbox.setChecked(False)
        preferences_dialog.mosaic_pixel_size_spinbox.setValue(3.0)

        preferences_dialog._apply_settings()

        from configparser import ConfigParser

        saved_config = ConfigParser()
        saved_config.read(temp_config_file)

        assert saved_config.get("VIEWS", "save_downsampled_overview") == "false"
        assert saved_config.get("VIEWS", "save_downsampled_well_images") == "true"
        assert saved_config.get("VIEWS", "display_mosaic_view") == "false"
        assert saved_config.get("VIEWS", "mosaic_view_target_pixel_size_um") == "3.0"

    def test_views_settings_applied_to_def(self, preferences_dialog):
        import control._def

        preferences_dialog.save_downsampled_overview_checkbox.setChecked(False)
        preferences_dialog.save_downsampled_checkbox.setChecked(True)
        preferences_dialog.display_mosaic_view_checkbox.setChecked(False)
        preferences_dialog.mosaic_pixel_size_spinbox.setValue(4.0)

        preferences_dialog._apply_live_settings()

        assert control._def.SAVE_DOWNSAMPLED_OVERVIEW is False
        assert control._def.SAVE_DOWNSAMPLED_WELL_IMAGES is True
        assert control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY is False
        assert control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM == 4.0

    def test_gallery_controls_exist_and_mirror_runtime_defaults(self, preferences_dialog):
        d = preferences_dialog
        assert d.mosaic_z_projection_combo.currentData() == control._def.MOSAIC_Z_PROJECTION.value
        assert d.record_snaps_checkbox.isChecked() is control._def.RECORD_SNAPS_IN_HISTORY
        assert d.ndviewer_light_command_edit.text() == control._def.NDVIEWER_LIGHT_COMMAND

    def test_gallery_settings_are_written_and_applied(self, preferences_dialog, temp_config_file):
        d = preferences_dialog
        originals = (
            control._def.MOSAIC_Z_PROJECTION,
            control._def.RECORD_SNAPS_IN_HISTORY,
            control._def.NDVIEWER_LIGHT_COMMAND,
        )
        try:
            d.mosaic_z_projection_combo.setCurrentIndex(d.mosaic_z_projection_combo.findData("last_plane"))
            d.record_snaps_checkbox.setChecked(not control._def.RECORD_SNAPS_IN_HISTORY)
            expected_snaps = d.record_snaps_checkbox.isChecked()
            d.ndviewer_light_command_edit.setText("  C:/tools/ndviewer_light  ")

            d._apply_settings()

            from configparser import ConfigParser

            saved = ConfigParser()
            saved.read(temp_config_file)
            assert saved.get("VIEWS", "mosaic_z_projection") == "last_plane"
            assert saved.get("VIEWS", "record_snaps_in_history") == ("true" if expected_snaps else "false")
            assert saved.get("VIEWS", "ndviewer_light_command") == "C:/tools/ndviewer_light"

            assert control._def.MOSAIC_Z_PROJECTION is control._def.ZProjectionMode.LAST_PLANE
            assert control._def.RECORD_SNAPS_IN_HISTORY is expected_snaps
            assert control._def.NDVIEWER_LIGHT_COMMAND == "C:/tools/ndviewer_light"
        finally:
            (
                control._def.MOSAIC_Z_PROJECTION,
                control._def.RECORD_SNAPS_IN_HISTORY,
                control._def.NDVIEWER_LIGHT_COMMAND,
            ) = originals

    def test_gallery_changes_do_not_require_restart(self, preferences_dialog):
        d = preferences_dialog
        d.mosaic_z_projection_combo.setCurrentIndex(d.mosaic_z_projection_combo.findData("last_plane"))
        d.record_snaps_checkbox.setChecked(not control._def.RECORD_SNAPS_IN_HISTORY)
        d.ndviewer_light_command_edit.setText("some/other/location")
        changes = {c[0]: c for c in d._get_changes()}
        for label in ("Z-stack projection", "Record snaps in history", "ndviewer_light location"):
            assert label in changes
            assert changes[label][3] is False
        assert changes["Z-stack projection"][2] == "last_plane"


# NOTE: This test class was added to verify RAM usage diagnostics via MCP.
# These tests may be modified or removed if the control._def/config architecture changes.
# See PR #424 for context on the design decisions.
class TestViewsTabDefIntegration:
    """Test that Views tab reads from control._def runtime state (for RAM usage diagnostics via MCP).

    The Views tab was changed to read from control._def module variables instead of
    config file. This enables MCP commands to modify view settings for RAM
    usage diagnostics, with changes reflected when the dialog opens.

    NOTE: These tests verify behavior specific to RAM usage diagnostics via MCP.
    If the settings architecture is refactored (e.g., to use a Settings class
    with Qt signals), these tests should be updated accordingly.
    """

    def test_ui_initializes_from_def_not_config(self, qtbot, sample_config, temp_config_file):
        """Verify UI reads from control._def, not config file, for Views settings."""
        import control._def

        # Set control._def values different from config file
        original_save = control._def.SAVE_DOWNSAMPLED_WELL_IMAGES
        original_mosaic = control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY

        try:
            # Config has: save=false, display_mosaic=true
            # Set control._def to opposite values
            control._def.SAVE_DOWNSAMPLED_WELL_IMAGES = True
            control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY = False

            # Create dialog - should read from _def, not config
            dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
            qtbot.addWidget(dialog)

            # UI should show _def values, not config values
            assert dialog.save_downsampled_checkbox.isChecked() is True  # _def=True, config=false
            assert dialog.display_mosaic_view_checkbox.isChecked() is False  # _def=False, config=true

        finally:
            # Restore original values
            control._def.SAVE_DOWNSAMPLED_WELL_IMAGES = original_save
            control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY = original_mosaic

    def test_change_detection_compares_against_def(self, qtbot, sample_config, temp_config_file):
        """Verify change detection uses control._def values, not config file."""
        import control._def

        original_save = control._def.SAVE_DOWNSAMPLED_WELL_IMAGES

        try:
            # Set control._def to True
            control._def.SAVE_DOWNSAMPLED_WELL_IMAGES = True

            dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
            qtbot.addWidget(dialog)

            # UI shows True (from control._def), don't change anything
            # Change detection should show NO changes (comparing UI=True vs control._def=True)
            changes = dialog._get_changes()
            save_changes = [c for c in changes if c[0] == "Save Downsampled Well Images"]
            assert len(save_changes) == 0, "Should not detect change when UI matches control._def"

            # Now change the checkbox
            dialog.save_downsampled_checkbox.setChecked(False)
            changes = dialog._get_changes()
            save_changes = [c for c in changes if c[0] == "Save Downsampled Well Images"]
            assert len(save_changes) == 1, "Should detect change when UI differs from control._def"

        finally:
            control._def.SAVE_DOWNSAMPLED_WELL_IMAGES = original_save

    def test_mcp_changes_reflected_in_dialog(self, qtbot, sample_config, temp_config_file):
        """Simulate MCP changing control._def values, verify dialog shows updated values."""
        import control._def

        original_mosaic_size = control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM
        original_save_overview = control._def.SAVE_DOWNSAMPLED_OVERVIEW

        try:
            # Simulate MCP changing values
            control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM = 5.0
            control._def.SAVE_DOWNSAMPLED_OVERVIEW = False

            # Open dialog - should show MCP-changed values
            dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
            qtbot.addWidget(dialog)

            assert dialog.mosaic_pixel_size_spinbox.value() == 5.0
            assert dialog.save_downsampled_overview_checkbox.isChecked() is False

        finally:
            control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM = original_mosaic_size
            control._def.SAVE_DOWNSAMPLED_OVERVIEW = original_save_overview

    def test_no_phantom_changes_after_mcp_modification(self, qtbot, sample_config, temp_config_file):
        """After MCP changes control._def, opening dialog should not show phantom changes."""
        import control._def

        original_overview = control._def.SAVE_DOWNSAMPLED_OVERVIEW

        try:
            # Simulate MCP toggling the overview-save flag
            control._def.SAVE_DOWNSAMPLED_OVERVIEW = not control._def.SAVE_DOWNSAMPLED_OVERVIEW

            dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
            qtbot.addWidget(dialog)

            # UI reflects control._def; change detection should NOT flag this as a phantom change.
            changes = dialog._get_changes()
            overview_changes = [c for c in changes if c[0] == "Save Downsampled Overview"]
            assert len(overview_changes) == 0, "Should not show phantom change for MCP-modified value"

        finally:
            control._def.SAVE_DOWNSAMPLED_OVERVIEW = original_overview


class TestDevTabVisibility:
    """Test Dev tab visibility controlled by Advanced > Developer Options > Show Dev Tab."""

    def test_dev_tab_hidden_by_default(self, qtbot, sample_config, temp_config_file):
        """Dev tab should be hidden when show_dev_tab config is not set or false."""
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        # Find Dev tab index
        dev_tab_index = None
        for i in range(dialog.tab_widget.count()):
            if dialog.tab_widget.tabText(i) == "Dev":
                dev_tab_index = i
                break

        assert dev_tab_index is not None, "Dev tab should exist"
        assert not dialog.tab_widget.isTabVisible(dev_tab_index), "Dev tab should be hidden by default"

    def test_dev_tab_visible_when_config_true(self, qtbot, temp_config_file):
        """Dev tab should be visible when show_dev_tab config is true."""
        config = ConfigParser()
        config.add_section("GENERAL")
        config.set("GENERAL", "file_saving_option", "OME_TIFF")
        config.set("GENERAL", "show_dev_tab", "true")

        with open(temp_config_file, "w") as f:
            config.write(f)

        dialog = control.widgets.PreferencesDialog(config, temp_config_file)
        qtbot.addWidget(dialog)

        # Find Dev tab index
        dev_tab_index = None
        for i in range(dialog.tab_widget.count()):
            if dialog.tab_widget.tabText(i) == "Dev":
                dev_tab_index = i
                break

        assert dev_tab_index is not None, "Dev tab should exist"
        assert dialog.tab_widget.isTabVisible(dev_tab_index), "Dev tab should be visible when config is true"

    def test_show_dev_tab_checkbox_updates_tab_visibility(self, qtbot, sample_config, temp_config_file):
        """Toggling Show Dev Tab checkbox should update Dev tab visibility."""
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        # Use the stored _dev_tab_index directly
        assert hasattr(dialog, "_dev_tab_index"), "Dialog should store Dev tab index"

        # Initially hidden
        assert not dialog.tab_widget.isTabVisible(dialog._dev_tab_index)

        # Toggle checkbox to show Dev tab - call the method directly to avoid Qt signal issues
        dialog._toggle_dev_tab_visibility(2)  # 2 = Qt.Checked
        assert dialog.tab_widget.isTabVisible(dialog._dev_tab_index), "Dev tab should be visible after checking"

        # Toggle back to hide
        dialog._toggle_dev_tab_visibility(0)  # 0 = Qt.Unchecked
        assert not dialog.tab_widget.isTabVisible(dialog._dev_tab_index), "Dev tab should be hidden after unchecking"

    def test_show_dev_tab_config_saved(self, qtbot, sample_config, temp_config_file):
        """Show Dev Tab setting should persist to config file."""
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        # Enable Show Dev Tab
        dialog.show_dev_tab_checkbox.setChecked(True)
        dialog._apply_settings()

        # Read back the config - show_dev_tab is stored in GENERAL section
        saved_config = ConfigParser()
        saved_config.read(temp_config_file)

        assert saved_config.has_section("GENERAL")
        assert saved_config.get("GENERAL", "show_dev_tab") == "true"

    def test_show_dev_tab_change_detected(self, qtbot, sample_config, temp_config_file):
        """Show Dev Tab change should be detected in _get_changes."""
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        # Enable Show Dev Tab
        dialog.show_dev_tab_checkbox.setChecked(True)

        changes = dialog._get_changes()
        dev_tab_changes = [c for c in changes if c[0] == "Show Dev Tab"]
        assert len(dev_tab_changes) == 1, "Should detect Show Dev Tab change"
        assert dev_tab_changes[0][1] == "False"  # old value
        assert dev_tab_changes[0][2] == "True"  # new value


class TestTiffCompressionSetting:
    """Tests for the TIFF Compression Level control on the General tab."""

    def test_defaults_to_off(self, preferences_dialog):
        assert preferences_dialog.tiff_compression_spinbox.value() == 0

    def test_initialized_from_config(self, qtbot, sample_config, temp_config_file):
        sample_config.set("GENERAL", "tiff_compression_level", "6")

        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        assert dialog.tiff_compression_spinbox.value() == 6

    def test_falls_back_to_the_level_in_effect(self, qtbot, sample_config, temp_config_file):
        """With no key in the config, show the running value rather than assuming a default."""
        import control._def

        original = control._def.TIFF_COMPRESSION_LEVEL
        try:
            control._def.TIFF_COMPRESSION_LEVEL = 3

            dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
            qtbot.addWidget(dialog)

            assert dialog.tiff_compression_spinbox.value() == 3
            assert not [c for c in dialog._get_changes() if c[0] == "TIFF Compression Level"]
        finally:
            control._def.TIFF_COMPRESSION_LEVEL = original

    def test_out_of_range_config_value_is_not_a_change(self, qtbot, sample_config, temp_config_file):
        """The spin box shows the nearest level it has, which is also the one in effect."""
        sample_config.set("GENERAL", "tiff_compression_level", "12")

        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        assert dialog.tiff_compression_spinbox.value() == 9
        assert not [c for c in dialog._get_changes() if c[0] == "TIFF Compression Level"]

    def test_only_shown_for_the_formats_that_support_it(self, preferences_dialog):
        for file_saving_label, visible in (
            ("Individual images", True),
            ("Multi-page TIFF", True),
            ("OME-TIFF", False),  # written through a memmap, which can't be compressed
            ("OME-Zarr 0.5", False),
        ):
            preferences_dialog.file_saving_combo.setCurrentText(file_saving_label)
            assert preferences_dialog.file_saving_combo.currentText() == file_saving_label
            assert preferences_dialog.tiff_compression_spinbox.isVisibleTo(preferences_dialog) is visible
            assert preferences_dialog.tiff_compression_label.isVisibleTo(preferences_dialog) is visible

    def test_change_is_detected_and_needs_no_restart(self, preferences_dialog):
        preferences_dialog.tiff_compression_spinbox.setValue(6)

        changes = {c[0]: c for c in preferences_dialog._get_changes()}
        assert changes["TIFF Compression Level"][1:] == ("0", "6", False)

    def test_saved_on_its_own(self, qtbot, preferences_dialog, temp_config_file):
        """A setting missing from _get_changes() is silently dropped when it is the only change."""
        preferences_dialog.tiff_compression_spinbox.setValue(9)

        with patch("qtpy.QtWidgets.QDialog.exec_", return_value=True):
            preferences_dialog.accept = MagicMock()
            preferences_dialog._save_and_close()

        saved = ConfigParser()
        saved.read(temp_config_file)
        assert saved.getint("GENERAL", "tiff_compression_level") == 9

    def test_save_pushes_level_to_def_module(self, qtbot, preferences_dialog):
        import control._def

        original = control._def.TIFF_COMPRESSION_LEVEL
        try:
            preferences_dialog.tiff_compression_spinbox.setValue(4)

            with patch("qtpy.QtWidgets.QDialog.exec_", return_value=True):
                preferences_dialog.accept = MagicMock()
                preferences_dialog._save_and_close()

            assert control._def.TIFF_COMPRESSION_LEVEL == 4
        finally:
            control._def.TIFF_COMPRESSION_LEVEL = original


class TestZarrSettings:
    """Zarr Compression (General tab) and Chunk Mode (Advanced tab)."""

    @pytest.fixture(autouse=True)
    def running_zarr_settings(self, monkeypatch):
        """Known running values, restored afterwards (saving pushes the new values to control._def)."""
        import control._def

        monkeypatch.setattr(control._def, "ZARR_COMPRESSION", control._def.ZarrCompression.FAST)
        monkeypatch.setattr(control._def, "ZARR_CHUNK_MODE", control._def.ZarrChunkMode.FULL_FRAME)

    @staticmethod
    def _save(dialog):
        with patch("qtpy.QtWidgets.QDialog.exec_", return_value=True):
            dialog.accept = MagicMock()
            dialog._save_and_close()

    def test_compression_saved_on_its_own(self, qtbot, preferences_dialog, temp_config_file):
        """A setting missing from _get_changes() is silently dropped when it is the only change."""
        import control._def

        preferences_dialog.zarr_compression_combo.setCurrentText("best")
        self._save(preferences_dialog)

        saved = ConfigParser()
        saved.read(temp_config_file)
        assert saved.get("GENERAL", "zarr_compression") == "best"
        assert control._def.ZARR_COMPRESSION is control._def.ZarrCompression.BEST

    def test_chunk_mode_saved_on_its_own(self, qtbot, preferences_dialog, temp_config_file):
        import control._def

        preferences_dialog.zarr_chunk_mode_combo.setCurrentText("tiled_512")
        self._save(preferences_dialog)

        saved = ConfigParser()
        saved.read(temp_config_file)
        assert saved.get("GENERAL", "zarr_chunk_mode") == "tiled_512"
        assert control._def.ZARR_CHUNK_MODE is control._def.ZarrChunkMode.TILED_512

    def test_changes_are_detected_and_need_no_restart(self, preferences_dialog):
        preferences_dialog.zarr_compression_combo.setCurrentText("balanced")
        preferences_dialog.zarr_chunk_mode_combo.setCurrentText("tiled_256")

        changes = {c[0]: c for c in preferences_dialog._get_changes()}
        assert changes["Zarr Compression"][1:] == ("fast", "balanced", False)
        assert changes["Zarr Chunk Mode"][1:] == ("full_frame", "tiled_256", False)

    def test_fall_back_to_the_values_in_effect(self, qtbot, sample_config, temp_config_file):
        """With no key in the config, show the running values rather than assuming the defaults."""
        import control._def

        control._def.ZARR_COMPRESSION = control._def.ZarrCompression.BALANCED
        control._def.ZARR_CHUNK_MODE = control._def.ZarrChunkMode.TILED_256

        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        assert dialog.zarr_compression_combo.currentText() == "balanced"
        assert dialog.zarr_chunk_mode_combo.currentText() == "tiled_256"
        assert not [c for c in dialog._get_changes() if c[0].startswith("Zarr")]

    def test_config_values_in_another_case_are_shown_and_not_a_change(self, qtbot, sample_config, temp_config_file):
        """Startup reads these ignoring case, so "BEST" is the compression in effect, not "none"."""
        sample_config.set("GENERAL", "zarr_compression", "BEST")
        sample_config.set("GENERAL", "zarr_chunk_mode", "Tiled_512")

        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        assert dialog.zarr_compression_combo.currentText() == "best"
        assert dialog.zarr_chunk_mode_combo.currentText() == "tiled_512"
        assert not [c for c in dialog._get_changes() if c[0].startswith("Zarr")]

    def test_invalid_config_values_show_the_values_in_effect(self, qtbot, sample_config, temp_config_file, monkeypatch):
        """Startup rejects these, so they can only come from an edit while Squid runs; the dialog must still open."""
        import control._def

        monkeypatch.setattr(control._def, "FILE_SAVING_OPTION", control._def.FileSavingOption.MULTI_PAGE_TIFF)
        sample_config.set("GENERAL", "file_saving_option", "ZARR_V4")
        sample_config.set("GENERAL", "zarr_compression", "fsat")

        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        # With no change listed, the combo box shows this format (whatever label it gives it)
        assert dialog._get_file_saving_option() == "MULTI_PAGE_TIFF"
        assert not [c for c in dialog._get_changes() if c[0] == "File Saving Format"]
        assert dialog.zarr_compression_combo.currentText() == "fast"

    def test_saving_another_setting_writes_these_in_canonical_form(self, qtbot, sample_config, temp_config_file):
        sample_config.set("GENERAL", "zarr_compression", "BEST")
        sample_config.set("GENERAL", "zarr_chunk_mode", "tiled-512")  # rejected: the value in effect is written

        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)
        dialog.saving_path_edit.setText("/some/other/path")
        assert dialog._apply_settings()

        saved = ConfigParser()
        saved.read(temp_config_file)
        assert saved.get("GENERAL", "zarr_compression") == "best"
        assert saved.get("GENERAL", "zarr_chunk_mode") == "full_frame"

    def test_6d_option_falls_back_to_the_value_in_effect(self, qtbot, sample_config, temp_config_file, monkeypatch):
        import control._def

        monkeypatch.setattr(control._def, "ZARR_USE_6D_FOV_DIMENSION", True)

        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)

        assert dialog.zarr_6d_fov_checkbox.isChecked()
        assert not [c for c in dialog._get_changes() if c[0] == "Use 6D FOV Dimension"]


class TestClickToMoveSettings:
    """Tests for the Click to Move group on the General tab."""

    def test_controls_default_to_module_constants(self, preferences_dialog):
        assert preferences_dialog.click_to_move_enable_checkbox.isChecked() is True
        assert preferences_dialog.click_to_move_z_fine_spinbox.value() == pytest.approx(5.0)
        assert preferences_dialog.click_to_move_z_coarse_spinbox.value() == pytest.approx(40.0)

    def test_round_trip_writes_three_keys(self, qtbot, preferences_dialog, temp_config_file):
        preferences_dialog.click_to_move_enable_checkbox.setChecked(False)
        preferences_dialog.click_to_move_z_fine_spinbox.setValue(0.5)
        preferences_dialog.click_to_move_z_coarse_spinbox.setValue(10.0)

        with patch("qtpy.QtWidgets.QDialog.exec_", return_value=True):
            preferences_dialog.accept = MagicMock()
            preferences_dialog._save_and_close()

        saved = ConfigParser()
        saved.read(temp_config_file)
        assert saved.get("GENERAL", "enable_click_to_move").lower() == "false"
        assert saved.getfloat("GENERAL", "live_view_z_step_um") == pytest.approx(0.5)
        assert saved.getfloat("GENERAL", "live_view_z_step_fast_um") == pytest.approx(10.0)

    def test_changes_do_not_require_restart(self, preferences_dialog):
        preferences_dialog.click_to_move_enable_checkbox.setChecked(False)
        preferences_dialog.click_to_move_z_fine_spinbox.setValue(2.0)
        preferences_dialog.click_to_move_z_coarse_spinbox.setValue(50.0)

        changes = {c[0]: c[3] for c in preferences_dialog._get_changes()}
        assert changes["Enable Click to Move"] is False
        assert changes["Z Step (Fine)"] is False
        assert changes["Z Step (Coarse)"] is False

    def test_save_pushes_z_steps_to_def_module(self, qtbot, preferences_dialog):
        import control._def

        preferences_dialog.click_to_move_z_fine_spinbox.setValue(2.5)
        preferences_dialog.click_to_move_z_coarse_spinbox.setValue(75.0)

        with patch("qtpy.QtWidgets.QDialog.exec_", return_value=True):
            preferences_dialog.accept = MagicMock()
            preferences_dialog._save_and_close()

        assert control._def.LIVE_VIEW_Z_STEP_UM == pytest.approx(2.5)
        assert control._def.LIVE_VIEW_Z_STEP_FAST_UM == pytest.approx(75.0)


class TestFilterWheelCompletionWindow:
    """Preferences > Advanced > Hardware Configuration: squid_filterwheel_completion_window_deg."""

    def test_missing_key_shows_off_and_is_not_a_change(self, preferences_dialog):
        assert preferences_dialog.wheel_window_spinbox.value() == 0.0
        assert preferences_dialog.wheel_window_spinbox.text() == "Off (exact slot)"
        assert not [c for c in preferences_dialog._get_changes() if c[0] == "Filter Wheel Completion Window"]

    def test_a_window_with_an_inline_comment_is_shown_not_cleared(self, qtbot, sample_config, temp_config_file):
        sample_config.set("GENERAL", "squid_filterwheel_completion_window_deg", "5  # degrees, 32 mm filters")
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)
        assert dialog.wheel_window_spinbox.value() == 5.0  # float() alone read this as 0 and a save cleared it
        assert not [c for c in dialog._get_changes() if c[0] == "Filter Wheel Completion Window"]

    def test_the_ini_value_is_shown(self, qtbot, sample_config, temp_config_file):
        sample_config.set("GENERAL", "squid_filterwheel_completion_window_deg", "5")
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)
        assert dialog.wheel_window_spinbox.value() == 5.0
        assert not [c for c in dialog._get_changes() if c[0] == "Filter Wheel Completion Window"]

    def test_a_change_needs_a_restart_and_is_saved_as_a_number_the_config_reader_parses(
        self, preferences_dialog, temp_config_file
    ):
        import control._def

        preferences_dialog.wheel_window_spinbox.setValue(5.0)
        change = [c for c in preferences_dialog._get_changes() if c[0] == "Filter Wheel Completion Window"]
        assert change == [("Filter Wheel Completion Window", "0 \u00b0", "5 \u00b0", True)]
        assert preferences_dialog._apply_settings()
        saved = ConfigParser()
        saved.read(temp_config_file)
        text = saved.get("GENERAL", "squid_filterwheel_completion_window_deg")
        assert control._def.conf_attribute_reader(text) == 5

    def test_the_range_stops_at_ten_degrees(self, preferences_dialog):
        preferences_dialog.wheel_window_spinbox.setValue(45.0)  # a whole slot: never a sensible window
        assert preferences_dialog.wheel_window_spinbox.value() == 10.0


class TestZMotorConfigNotInPreferences:
    """z_motor_config names the Z hardware the machine has, so it is set in the config file, not in
    Preferences. Saving Preferences must leave it exactly as written."""

    def test_saving_leaves_the_z_motor_config_as_written(self, qtbot, sample_config, temp_config_file):
        sample_config.set("GENERAL", "z_motor_config", "STEPPER + PIEZO  # piezo fitted")
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)
        dialog.binning_spinbox.setValue(4)
        assert dialog._apply_settings()
        saved = ConfigParser()
        saved.read(temp_config_file)
        assert saved.get("GENERAL", "z_motor_config") == "STEPPER + PIEZO  # piezo fitted"

    def test_saving_does_not_add_a_z_motor_config(self, preferences_dialog, temp_config_file):
        preferences_dialog.binning_spinbox.setValue(4)
        assert preferences_dialog._apply_settings()
        saved = ConfigParser()
        saved.read(temp_config_file)
        assert not saved.has_option("GENERAL", "z_motor_config")


class TestIlluminationIntensityFactorIsReadOnly:
    """illumination_intensity_factor matches the light source hardware (0.6 Squid LEDs, 0.8 laser engine, 1.0 full
    range) and reaches the controller only at start-up: Preferences shows the value in effect and never changes it."""

    def test_the_factor_in_effect_is_shown(self, qtbot, sample_config, temp_config_file, monkeypatch):
        import control._def

        monkeypatch.setattr(control._def, "ILLUMINATION_INTENSITY_FACTOR", 0.8)
        sample_config.set("GENERAL", "illumination_intensity_factor", "0.6")  # edited since start-up
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)
        assert dialog.illumination_factor_label.text() == "0.8"
        assert "illumination_intensity_factor" in dialog.illumination_factor_label.toolTip()

    def test_saving_leaves_the_factor_as_written(self, qtbot, sample_config, temp_config_file):
        sample_config.set("GENERAL", "illumination_intensity_factor", "0.8  # laser engine")
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)
        dialog.binning_spinbox.setValue(4)
        assert dialog._apply_settings()
        saved = ConfigParser()
        saved.read(temp_config_file)
        assert saved.get("GENERAL", "illumination_intensity_factor") == "0.8  # laser engine"

    def test_saving_does_not_add_the_factor(self, preferences_dialog, temp_config_file):
        preferences_dialog.binning_spinbox.setValue(4)
        assert preferences_dialog._apply_settings()
        saved = ConfigParser()
        saved.read(temp_config_file)
        assert not saved.has_option("GENERAL", "illumination_intensity_factor")

    def test_saving_does_not_change_the_factor_in_effect(self, qtbot, sample_config, temp_config_file, monkeypatch):
        import control._def

        monkeypatch.setattr(control._def, "ILLUMINATION_INTENSITY_FACTOR", 0.8)
        sample_config.set("GENERAL", "illumination_intensity_factor", "0.6")
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)
        assert not [c for c in dialog._get_changes() if "Illumination Intensity Factor" in c[0]]
        assert dialog._apply_settings()
        assert control._def.ILLUMINATION_INTENSITY_FACTOR == 0.8


class TestZStackOrderDropdownPreference:
    """The opt-in Z-stack order dropdown (Channel First / Z First) is switched from Preferences, live."""

    def test_checkbox_is_off_when_the_ini_has_no_key(self, preferences_dialog):
        assert preferences_dialog.z_stack_order_dropdown_checkbox.isChecked() is False

    def test_checkbox_reflects_the_ini(self, qtbot, sample_config, temp_config_file, sync_def_with_config):
        sample_config.set("GENERAL", "enable_z_stack_order_selection", "True")
        dialog = control.widgets.PreferencesDialog(sample_config, temp_config_file)
        qtbot.addWidget(dialog)
        assert dialog.z_stack_order_dropdown_checkbox.isChecked() is True

    def test_turning_it_on_is_a_live_change(self, preferences_dialog):
        preferences_dialog.z_stack_order_dropdown_checkbox.setChecked(True)
        assert ("Z-stack Order Dropdown", "False", "True", False) in preferences_dialog._get_changes()

    def test_apply_writes_the_ini_and_flips_the_runtime_flag(self, preferences_dialog, monkeypatch):
        monkeypatch.setattr(control._def, "ENABLE_Z_STACK_ORDER_SELECTION", False)
        preferences_dialog.z_stack_order_dropdown_checkbox.setChecked(True)

        assert preferences_dialog._apply_settings() is True

        assert preferences_dialog.config.get("GENERAL", "enable_z_stack_order_selection") == "true"
        assert control._def.ENABLE_Z_STACK_ORDER_SELECTION is True


class _FakePriorStage:
    """What the dialog uses of PriorStage: the SMS/SAS values, their physical units, and the setters. Like PriorStage,
    a setter that raises leaves its value unknown (None), since the controller may have taken it all the same."""

    def __init__(self, speed=100, acceleration=100, failing=(), taken_anyway=False):
        self.speed = speed
        self.acceleration = acceleration
        # Settings the controller doesn't confirm, each a command ("SMS": every SMS, as from an unanswering stage) or a
        # (command, value): the setter raises. With taken_anyway the controller has the value all the same (only the
        # reply was lost).
        self.failing = set(failing)
        self.taken_anyway = taken_anyway
        self.controller = {"SMS": speed, "SAS": acceleration}  # what the controller actually has
        self.sent = []

    def get_max_speed_mm_s(self):
        return self.controller["SMS"] * 0.06  # H117(1MM): 60 um/s per step

    def get_acceleration_mm_s2(self):
        return self.controller["SAS"] * 0.2855  # H117(1MM): 285.5 um/s^2 per step

    def _set(self, command, attr, value):
        self.sent.append((command, value))
        setattr(self, attr, None)
        if command in self.failing or (command, value) in self.failing:
            if self.taken_anyway:
                self.controller[command] = value
            raise squid.exceptions.SquidError(f"Prior stage did not take {command} {value}: no reply")
        self.controller[command] = value
        setattr(self, attr, value)

    def set_max_speed(self, value):
        self._set("SMS", "speed", value)

    def set_acceleration(self, value):
        self._set("SAS", "acceleration", value)


class TestPriorStageSettings:
    """Preferences > Advanced > Prior Stage: SMS/SAS 1-1000, saved to the ini and sent to the stage on Save."""

    @pytest.fixture
    def prior_rig(self, monkeypatch):
        import control._def

        monkeypatch.setattr(control._def, "USE_PRIOR_STAGE", True)
        # Restored after the test: Save writes the new values into control._def.
        monkeypatch.setattr(control._def, "PRIOR_STAGE_MAX_SPEED", 100)
        monkeypatch.setattr(control._def, "PRIOR_STAGE_ACCELERATION", 100)
        monkeypatch.setattr(control._def, "PRIOR_STAGE_MAX_SPEED_LIMIT", 1000)
        monkeypatch.setattr(control._def, "PRIOR_STAGE_ACCELERATION_LIMIT", 1000)
        # Some tests also save an unrelated setting, which Save writes into control._def too.
        monkeypatch.setattr(control._def, "FILE_SAVING_OPTION", control._def.FILE_SAVING_OPTION)

    def _dialog(self, qtbot, config, path, stage=None):
        dialog = control.widgets.PreferencesDialog(config, path, stage=stage)
        qtbot.addWidget(dialog)
        return dialog

    def test_hidden_and_not_written_without_a_prior_stage(self, qtbot, sample_config, temp_config_file, monkeypatch):
        import control._def

        monkeypatch.setattr(control._def, "USE_PRIOR_STAGE", False)
        dialog = self._dialog(qtbot, sample_config, temp_config_file)
        assert dialog.prior_speed_spinbox is None
        assert dialog._apply_settings()
        saved = ConfigParser()
        saved.read(temp_config_file)
        assert not saved.has_option("GENERAL", "prior_stage_max_speed")

    def test_shows_the_ini_values_and_their_physical_units(self, qtbot, sample_config, temp_config_file, prior_rig):
        sample_config.set("GENERAL", "prior_stage_max_speed", "500")
        sample_config.set("GENERAL", "prior_stage_acceleration", "400")
        dialog = self._dialog(qtbot, sample_config, temp_config_file, stage=_FakePriorStage(500, 400))
        assert dialog.prior_speed_spinbox.value() == 500
        assert dialog.prior_accel_spinbox.value() == 400
        assert dialog.prior_speed_physical_label.text() == "≈ 30.0 mm/s"
        assert dialog.prior_accel_physical_label.text() == "≈ 114.2 mm/s²"
        dialog.prior_speed_spinbox.setValue(1000)
        assert dialog.prior_speed_physical_label.text() == "≈ 60.0 mm/s"
        assert not [c for c in dialog._get_changes() if c[0] == "Prior Stage Acceleration"]

    def test_range_is_1_to_1000(self, qtbot, sample_config, temp_config_file, prior_rig):
        dialog = self._dialog(qtbot, sample_config, temp_config_file)
        for spinbox in (dialog.prior_speed_spinbox, dialog.prior_accel_spinbox):
            assert (spinbox.minimum(), spinbox.maximum()) == (1, 1000)

    def test_the_rig_ceilings_cap_the_range(self, qtbot, sample_config, temp_config_file, prior_rig, monkeypatch):
        import control._def

        monkeypatch.setattr(control._def, "PRIOR_STAGE_MAX_SPEED_LIMIT", 200)
        monkeypatch.setattr(control._def, "PRIOR_STAGE_ACCELERATION_LIMIT", 500)
        # Values saved before the ceiling existed: shown at the ceiling, and not listed as a change.
        sample_config.set("GENERAL", "prior_stage_max_speed", "300")
        sample_config.set("GENERAL", "prior_stage_acceleration", "750")
        dialog = self._dialog(qtbot, sample_config, temp_config_file)
        assert dialog.prior_speed_spinbox.maximum() == 200
        assert dialog.prior_accel_spinbox.maximum() == 500
        assert (dialog.prior_speed_spinbox.value(), dialog.prior_accel_spinbox.value()) == (200, 500)
        assert not [c for c in dialog._get_changes() if c[0].startswith("Prior Stage")]
        dialog.prior_speed_spinbox.setValue(250)
        assert dialog.prior_speed_spinbox.value() == 200

    def test_an_out_of_range_ini_value_is_not_reported_as_a_change(
        self, qtbot, sample_config, temp_config_file, prior_rig
    ):
        sample_config.set("GENERAL", "prior_stage_max_speed", "5000")  # the controller would clamp it to 1000
        dialog = self._dialog(qtbot, sample_config, temp_config_file)
        assert dialog.prior_speed_spinbox.value() == 1000
        assert not [c for c in dialog._get_changes() if c[0].startswith("Prior Stage")]

    def test_save_writes_the_ini_and_sends_only_what_changed_to_the_stage(
        self, qtbot, sample_config, temp_config_file, prior_rig
    ):
        import control._def

        stage = _FakePriorStage()
        dialog = self._dialog(qtbot, sample_config, temp_config_file, stage=stage)
        dialog.prior_speed_spinbox.setValue(500)
        assert [c for c in dialog._get_changes() if c[0].startswith("Prior Stage")] == [
            ("Prior Stage Max Speed", "100", "500", False)
        ]
        assert dialog._apply_settings()
        saved = ConfigParser()
        saved.read(temp_config_file)
        assert saved.get("GENERAL", "prior_stage_max_speed") == "500"
        assert saved.get("GENERAL", "prior_stage_acceleration") == "100"
        assert control._def.PRIOR_STAGE_MAX_SPEED == 500
        assert stage.sent == [("SMS", 500)]

    def test_save_without_a_stage_still_saves(self, qtbot, sample_config, temp_config_file, prior_rig):
        import control._def

        dialog = self._dialog(qtbot, sample_config, temp_config_file)
        assert dialog.prior_speed_physical_label.text() == ""
        dialog.prior_accel_spinbox.setValue(250)
        assert dialog._apply_settings()
        assert control._def.PRIOR_STAGE_ACCELERATION == 250

    def test_a_stage_that_does_not_take_the_change_blocks_save_and_keeps_it_pending(
        self, qtbot, sample_config, temp_config_file, prior_rig
    ):
        import control._def

        stage = _FakePriorStage(failing={("SMS", 400)})
        dialog = self._dialog(qtbot, sample_config, temp_config_file, stage=stage)
        dialog.prior_speed_spinbox.setValue(400)
        select_file_saving_option(dialog, "INDIVIDUAL_IMAGES")  # an unrelated change saved in the same click
        with patch.object(QMessageBox, "warning") as mock_warning:
            assert not dialog._apply_settings()
        mock_warning.assert_called_once()
        assert "no reply" in mock_warning.call_args[0][2]
        # Nothing written: the ini, the running values and the stage keep the old values ...
        saved = ConfigParser()
        saved.read(temp_config_file)
        assert not saved.has_option("GENERAL", "prior_stage_max_speed")
        assert saved.get("GENERAL", "file_saving_option") == "OME_TIFF"
        assert control._def.PRIOR_STAGE_MAX_SPEED == 100
        assert stage.speed == 100
        # ... so the change is still pending, and a retry sends it again.
        assert ("Prior Stage Max Speed", "100", "400", False) in dialog._get_changes()
        stage.failing.clear()
        assert dialog._apply_settings()
        assert stage.speed == 400
        assert control._def.PRIOR_STAGE_MAX_SPEED == 400

    def test_save_and_close_keeps_the_dialog_open_when_the_stage_does_not_take_the_change(
        self, qtbot, sample_config, temp_config_file, prior_rig
    ):
        dialog = self._dialog(qtbot, sample_config, temp_config_file, stage=_FakePriorStage(failing={"SAS"}))
        dialog.prior_accel_spinbox.setValue(250)
        with patch.object(QMessageBox, "warning"):
            dialog._save_and_close()
        assert dialog.result() != QDialog.Accepted

    def test_when_only_one_setting_is_taken_it_is_put_back(self, qtbot, sample_config, temp_config_file, prior_rig):
        stage = _FakePriorStage(failing={("SAS", 250)})
        dialog = self._dialog(qtbot, sample_config, temp_config_file, stage=stage)
        dialog.prior_speed_spinbox.setValue(400)
        dialog.prior_accel_spinbox.setValue(250)
        with patch.object(QMessageBox, "warning") as mock_warning:
            assert not dialog._apply_settings()
        # The acceleration is unknown after its failure, so it's sent again too.
        assert stage.sent == [("SMS", 400), ("SAS", 250), ("SMS", 100), ("SAS", 100)]
        assert (stage.speed, stage.acceleration) == (100, 100)
        assert "could not be put back" not in mock_warning.call_args[0][2]

    def test_a_setting_taken_despite_a_lost_reply_is_put_back(self, qtbot, sample_config, temp_config_file, prior_rig):
        # The controller took 400 but its read-back was lost, so the setter raised: 100 goes back all the same.
        stage = _FakePriorStage(failing={("SMS", 400)}, taken_anyway=True)
        dialog = self._dialog(qtbot, sample_config, temp_config_file, stage=stage)
        dialog.prior_speed_spinbox.setValue(400)
        with patch.object(QMessageBox, "warning"):
            assert not dialog._apply_settings()
        assert stage.sent == [("SMS", 400), ("SMS", 100)]
        assert stage.controller == {"SMS": 100, "SAS": 100}
        assert stage.speed == 100

    def test_putting_back_keeps_a_running_value_above_the_ceiling_at_the_ceiling(
        self, qtbot, sample_config, temp_config_file, prior_rig, monkeypatch
    ):
        import control._def

        # Configured above this rig's ceiling, so the stage started at the ceiling, 200.
        monkeypatch.setattr(control._def, "PRIOR_STAGE_MAX_SPEED", 300)
        monkeypatch.setattr(control._def, "PRIOR_STAGE_MAX_SPEED_LIMIT", 200)
        stage = _FakePriorStage(speed=200, failing={("SAS", 250)})
        dialog = self._dialog(qtbot, sample_config, temp_config_file, stage=stage)
        dialog.prior_accel_spinbox.setValue(250)
        with patch.object(QMessageBox, "warning") as mock_warning:
            assert not dialog._apply_settings()
        assert stage.sent == [("SAS", 250), ("SAS", 100)]
        assert "could not be put back" not in mock_warning.call_args[0][2]

    def test_the_user_is_told_when_the_stage_cannot_be_put_back(
        self, qtbot, sample_config, temp_config_file, prior_rig
    ):
        stage = _FakePriorStage(failing={"SMS"}, taken_anyway=True)
        dialog = self._dialog(qtbot, sample_config, temp_config_file, stage=stage)
        dialog.prior_speed_spinbox.setValue(400)
        with patch.object(QMessageBox, "warning") as mock_warning:
            assert not dialog._apply_settings()
        assert stage.sent == [("SMS", 400), ("SMS", 100)]
        assert "could not be put back" in mock_warning.call_args[0][2]

    def test_a_failed_config_write_puts_the_stage_back(
        self, qtbot, sample_config, temp_config_file, prior_rig, tmp_path
    ):
        import control._def

        stage = _FakePriorStage()
        dialog = self._dialog(qtbot, sample_config, temp_config_file, stage=stage)
        dialog.config_filepath = str(tmp_path)  # a directory: opening it for writing raises OSError
        dialog.prior_speed_spinbox.setValue(400)
        with patch.object(QMessageBox, "warning") as mock_warning:
            assert not dialog._apply_settings()
        assert "Failed to save configuration" in mock_warning.call_args[0][2]
        assert stage.sent == [("SMS", 400), ("SMS", 100)]
        assert stage.controller == {"SMS": 100, "SAS": 100}
        assert control._def.PRIOR_STAGE_MAX_SPEED == 100

    def test_a_failed_config_write_keeps_the_change_pending(
        self, qtbot, sample_config, temp_config_file, prior_rig, tmp_path
    ):
        import control._def

        stage = _FakePriorStage()
        dialog = self._dialog(qtbot, sample_config, temp_config_file, stage=stage)
        dialog.config_filepath = str(tmp_path)  # a directory: opening it for writing raises OSError
        dialog.prior_speed_spinbox.setValue(200)
        with patch.object(QMessageBox, "warning"):
            dialog._save_and_close()
            dialog._save_and_close()  # Save again: sent and written again, not closed as if nothing changed
        assert dialog.result() != QDialog.Accepted
        assert stage.sent == [("SMS", 200), ("SMS", 100)] * 2
        dialog.config_filepath = temp_config_file
        dialog._save_and_close()
        assert dialog.result() == QDialog.Accepted
        saved = ConfigParser()
        saved.read(temp_config_file)
        assert saved.get("GENERAL", "prior_stage_max_speed") == "200"
        assert (stage.controller["SMS"], control._def.PRIOR_STAGE_MAX_SPEED) == (200, 200)

    def test_an_unanswering_stage_does_not_block_saving_other_settings(
        self, qtbot, sample_config, temp_config_file, prior_rig
    ):
        stage = _FakePriorStage(failing={"SMS", "SAS"})
        dialog = self._dialog(qtbot, sample_config, temp_config_file, stage=stage)
        select_file_saving_option(dialog, "INDIVIDUAL_IMAGES")
        assert dialog._apply_settings()
        assert stage.sent == []

    def test_a_stage_left_unknown_is_not_touched_when_its_settings_do_not_change(
        self, qtbot, sample_config, temp_config_file, prior_rig
    ):
        # After a failure that couldn't be put back, saving other settings doesn't retry the stage.
        stage = _FakePriorStage(speed=None, failing={"SMS"})
        dialog = self._dialog(qtbot, sample_config, temp_config_file, stage=stage)
        select_file_saving_option(dialog, "INDIVIDUAL_IMAGES")
        with patch.object(QMessageBox, "warning"):
            assert dialog._apply_settings()
        assert stage.sent == []


class TestWidefieldLimit:
    KEY = ("GENERAL", "widefield_max_intensity_percent")

    def _dialog(self, qtbot, config, path, value=None):
        if value is not None:
            config.set(*self.KEY, value)
        dialog = control.widgets.PreferencesDialog(config, str(path))
        qtbot.addWidget(dialog)
        return dialog

    @pytest.mark.parametrize("value", ["0.005", "33.333"])
    def test_a_hand_written_limit_is_kept(
        self, qtbot, sample_config, temp_config_file, sync_def_with_config, monkeypatch, value
    ):
        monkeypatch.setattr(control._def, "WIDEFIELD_MAX_INTENSITY_PERCENT", float(value))
        dialog = self._dialog(qtbot, sample_config, temp_config_file, value)
        assert not any(change[0] == "Widefield Laser Limit" for change in dialog._get_changes())
        assert dialog._apply_settings()
        assert sample_config.get(*self.KEY) == value
        assert control._def.WIDEFIELD_MAX_INTENSITY_PERCENT == float(value)
        dialog.widefield_limit_spinbox.setValue(12.5)
        assert dialog._apply_settings()
        assert sample_config.get(*self.KEY) == "12.5"

    def test_the_key_is_not_added_without_a_limit(
        self, qtbot, sample_config, temp_config_file, sync_def_with_config, monkeypatch
    ):
        monkeypatch.setattr(control._def, "WIDEFIELD_MAX_INTENSITY_PERCENT", 100.0)
        dialog = self._dialog(qtbot, sample_config, temp_config_file)
        assert dialog._apply_settings()
        assert not sample_config.has_option(*self.KEY)
