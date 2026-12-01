"""Tracking says when it drives the microscope, for the agent session (it runs on its own thread, with no input of a
human at that moment)."""

from unittest.mock import MagicMock

import pytest

import control.core.core as core


@pytest.fixture
def tracking(qtbot, monkeypatch):
    monkeypatch.setattr(core.tracking, "Tracker_Image", MagicMock())  # the trackers of OpenCV are not in each build
    monkeypatch.setattr(core, "QThread", MagicMock())
    monkeypatch.setattr(core, "TrackingWorker", MagicMock())
    # the signal with the mode of before takes only a real channel: the stand-in of the live controller gives none
    monkeypatch.setattr(core.TrackingController, "signal_current_configuration", MagicMock())
    return core.TrackingController(*(MagicMock() for _ in range(7)))


def test_tracking_is_active_from_its_start_until_the_mode_of_before_is_set_again(tracking):
    assert not tracking.is_active()
    tracking.start_tracking()
    assert tracking.is_active()
    tracking.stop_tracking()  # a request: the worker still runs
    assert tracking.is_active()
    tracking._on_tracking_stopped()  # the worker ended: the mode of before is set again
    assert not tracking.is_active()


def test_tracking_is_not_active_after_an_end_whose_last_step_fails(tracking):
    tracking.start_tracking()
    tracking.liveController.set_microscope_mode.side_effect = RuntimeError("the controller does not answer")
    with pytest.raises(RuntimeError):
        tracking._on_tracking_stopped()
    assert not tracking.is_active()
