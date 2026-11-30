"""A setting that the Preferences dialog applies without a restart is used by the code that reads it.

The dialog assigns control._def.NAME (PreferencesDialog._apply_live_settings). A module that reads the bare name
after `from control._def import *` holds the value from the moment it was imported and never sees the change.
"""

import pytest

import control._def
import control.microscope


@pytest.fixture
def scope():
    microscope = control.microscope.Microscope.build_from_global_config(True)
    yield microscope
    microscope.close()


def test_led_matrix_colour_factors_changed_while_running_reach_the_next_illumination_update(scope, monkeypatch):
    live = scope.live_controller
    channel = next(
        channel
        for channel in live.get_channels(scope.objective_store.current_objective)
        if channel.name == "BF LED matrix full"
    )
    live.currentConfiguration = channel
    sent = []
    microcontroller = scope.low_level_drivers.microcontroller
    monkeypatch.setattr(microcontroller, "set_illumination_led_matrix", lambda source, r, g, b: sent.append((r, g, b)))
    # What saving the Preferences dialog does.
    monkeypatch.setattr(control._def, "LED_MATRIX_R_FACTOR", 0.25)
    monkeypatch.setattr(control._def, "LED_MATRIX_G_FACTOR", 0.5)
    monkeypatch.setattr(control._def, "LED_MATRIX_B_FACTOR", 0.75)

    live.update_illumination()

    level = channel.illumination_intensity / 100
    assert sent == [pytest.approx((level * 0.25, level * 0.5, level * 0.75))]


def _worker_stand_in():
    """Enough of a MultiPointWorker for the two methods that choose the contrast autofocus channel."""
    from unittest.mock import MagicMock

    worker = MagicMock()
    worker.do_autofocus = True
    worker.do_reflection_af = False
    worker.NZ = 1
    worker.af_fov_count = 0
    worker.selected_configurations = []
    return worker


def test_the_autofocus_channel_changed_while_running_is_the_one_the_next_acquisition_focuses_with(monkeypatch):
    from control.core.multi_point_worker import MultiPointWorker

    # What saving the Preferences dialog does.
    monkeypatch.setattr(control._def, "MULTIPOINT_AUTOFOCUS_CHANNEL", "Fluorescence 561 nm Ex")
    worker = _worker_stand_in()

    MultiPointWorker.perform_autofocus(worker, "region_1", 0)

    asked_for = [call.args[1] for call in worker.liveController.get_channel_by_name.call_args_list]
    assert asked_for == ["Fluorescence 561 nm Ex"]


def test_the_autofocus_channel_changed_while_running_counts_among_the_wavelengths_of_the_run(monkeypatch):
    from control.core.multi_point_worker import MultiPointWorker

    monkeypatch.setattr(control._def, "MULTIPOINT_AUTOFOCUS_CHANNEL", "Fluorescence 561 nm Ex")
    worker = _worker_stand_in()

    MultiPointWorker._compute_illumination_wavelengths(worker)

    asked_for = [call.args[1] for call in worker.liveController.get_channel_by_name.call_args_list]
    assert asked_for == ["Fluorescence 561 nm Ex"]


def test_the_default_saving_path_changed_while_running_is_offered_when_no_path_was_used_before(tmp_path, monkeypatch):
    import control.widgets

    monkeypatch.chdir(tmp_path)  # no cache/last_saving_path.txt here
    monkeypatch.setattr(control._def, "DEFAULT_SAVING_PATH", str(tmp_path / "new default"))

    assert control.widgets.get_last_used_saving_path() == str(tmp_path / "new default")
