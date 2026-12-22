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


def _controller_with_contrast_autofocus(monkeypatch):
    """A simulated controller with contrast autofocus on, and the names of the channels autofocus asked for."""
    import tests.control.test_stubs as ts
    from tests.control.test_MultiPointController import CountingTracker, add_some_coordinates, select_some_configs

    monkeypatch.setattr(control._def, "MERGE_CHANNELS", False)
    scope = control.microscope.Microscope.build_from_global_config(True)
    tracker = CountingTracker()
    controller = ts.get_test_multi_point_controller(microscope=scope, callbacks=tracker.get_callbacks())
    add_some_coordinates(controller)
    select_some_configs(controller, scope.objective_store.current_objective)
    controller.set_af_flag(True)
    asked_for = []
    real_lookup = controller.liveController.get_channel_by_name

    def lookup(objective, name):
        asked_for.append(name)
        return real_lookup(objective, name)

    monkeypatch.setattr(controller.liveController, "get_channel_by_name", lookup)
    channels = [c.name for c in controller.liveController.get_channels(scope.objective_store.current_objective)]
    return scope, tracker, controller, asked_for, channels


def test_the_autofocus_channel_changed_in_preferences_is_the_one_the_next_acquisition_focuses_with(monkeypatch):
    scope, tracker, controller, asked_for, channels = _controller_with_contrast_autofocus(monkeypatch)
    other = next(name for name in channels if name != control._def.MULTIPOINT_AUTOFOCUS_CHANNEL)
    # What saving the Preferences dialog does.
    monkeypatch.setattr(control._def, "MULTIPOINT_AUTOFOCUS_CHANNEL", other)

    controller.run_acquisition()
    assert tracker.finished_event.wait(60)
    controller.thread.join(10)
    scope.close()

    assert controller.last_end_reason == "completed"
    assert asked_for and set(asked_for) == {other}


def test_an_acquisition_keeps_the_autofocus_channel_it_started_with(monkeypatch):
    # Preferences can be saved while a run is in progress, also with a name that is no channel.
    scope, tracker, controller, asked_for, channels = _controller_with_contrast_autofocus(monkeypatch)
    started_with = control._def.MULTIPOINT_AUTOFOCUS_CHANNEL
    changed = []

    def change_at_the_first_image(frame, info):
        if not changed:
            changed.append(True)
            monkeypatch.setattr(control._def, "MULTIPOINT_AUTOFOCUS_CHANNEL", "no such channel")

    import dataclasses

    controller.callbacks = dataclasses.replace(controller.callbacks, signal_new_image=change_at_the_first_image)

    controller.run_acquisition()
    assert tracker.finished_event.wait(60)
    controller.thread.join(10)
    scope.close()

    assert changed and controller.last_end_reason == "completed"
    assert set(asked_for) == {started_with}


def test_an_acquisition_with_an_autofocus_channel_that_does_not_exist_is_refused_at_the_start(monkeypatch):
    scope, tracker, controller, asked_for, channels = _controller_with_contrast_autofocus(monkeypatch)
    monkeypatch.setattr(control._def, "MULTIPOINT_AUTOFOCUS_CHANNEL", "no such channel")

    controller.run_acquisition()
    assert tracker.finished_event.wait(30)
    scope.close()

    assert controller.last_end_reason == "failed_to_start"
    assert tracker.image_count == 0


def test_the_autofocus_channel_counts_among_the_wavelengths_of_the_run():
    from unittest.mock import MagicMock

    from control.core.multi_point_worker import MultiPointWorker

    worker = MagicMock()
    worker.do_autofocus = True
    worker.do_reflection_af = False
    worker.selected_configurations = []
    worker._autofocus_channel_name = "Fluorescence 561 nm Ex"
    worker.liveController.get_channel_by_name.return_value.get_illumination_wavelength.return_value = 561

    wavelengths = MultiPointWorker._compute_illumination_wavelengths(worker)

    assert wavelengths == [561]
    assert worker.liveController.get_channel_by_name.call_args.args[1] == "Fluorescence 561 nm Ex"


def test_the_default_saving_path_changed_while_running_is_offered_when_no_path_was_used_before(tmp_path, monkeypatch):
    import control.widgets

    monkeypatch.chdir(tmp_path)  # no cache/last_saving_path.txt here
    monkeypatch.setattr(control._def, "DEFAULT_SAVING_PATH", str(tmp_path / "new default"))

    assert control.widgets.get_last_used_saving_path() == str(tmp_path / "new default")
