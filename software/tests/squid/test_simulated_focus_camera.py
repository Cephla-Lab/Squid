"""The simulated focus camera draws the reflections it is given, on the part of the sensor that is set as the crop."""

import threading

import numpy as np
import pytest

import control._def
import squid.camera.utils
import squid.config
from squid.camera.simulated_focus_camera import SimulatedFocusCamera
from squid.laser_af_optics import Spot

IN_FOCUS = Spot(x_um=0.0, radius_x_um=27.6, radius_y_um=27.6, peak=1.0)


@pytest.fixture
def camera():
    camera = SimulatedFocusCamera(squid.config.get_autofocus_camera_config())
    camera.set_exposure_time(control._def.FOCUS_CAMERA_EXPOSURE_TIME_MS)
    camera.set_analog_gain(control._def.FOCUS_CAMERA_ANALOG_GAIN)
    camera.start_streaming()
    yield camera
    camera.close()


def _frame(camera):
    camera.send_trigger()
    return camera.read_frame()


def _brightest(frame):
    smooth = frame.astype(float)
    column, row = smooth.sum(axis=0), smooth.sum(axis=1)
    return int(column.argmax()), int(row.argmax())


def test_the_shipped_focus_camera(camera):
    assert camera.get_resolution() == (3088, 2064)
    assert camera.get_pixel_size_unbinned_um() == camera.get_pixel_size_binned_um() == 2.4
    assert camera.get_region_of_interest() == (0, 0, 3088, 2064)
    low, high = camera.get_exposure_limits()
    assert low <= 0.8 <= high  # the shipped exposure


def _level(frame):
    """Of the spot in the middle of the sensor, without the noise of a single pixel."""
    return frame[1031:1034, 1543:1546].mean() - 1


def test_dark_until_it_is_connected(camera):
    frame = _frame(camera)
    assert frame.shape == (2064, 3088) and frame.dtype == np.uint8
    assert frame.max() == 0  # no noise: nothing that could be taken for a spot
    camera.connect(lambda: [])
    assert 1 <= _frame(camera).max() <= 4


def test_a_spot_in_the_middle(camera):
    camera.connect(lambda: [IN_FOCUS])
    frame = _frame(camera)
    assert _brightest(frame) == pytest.approx((1544, 1032), abs=2)
    assert _level(frame) == pytest.approx(0.6 * 255, rel=0.05)


def test_a_spot_beside_it(camera):
    camera.connect(lambda: [IN_FOCUS, Spot(x_um=240.0, radius_x_um=27.6, radius_y_um=27.6, peak=0.5)])
    row = _frame(camera)[1032].astype(float)
    assert row[1640:1649].mean() == pytest.approx(row[1540:1549].mean() / 2, rel=0.1)


def test_the_crop_is_that_part_of_the_sensor(camera):
    camera.connect(lambda: [IN_FOCUS])
    camera.set_region_of_interest(1400, 1000, 800, 200)
    frame = _frame(camera)
    assert frame.shape == (200, 800)
    assert _brightest(frame) == pytest.approx((144, 32), abs=2)
    assert camera.get_resolution() == (3088, 2064)  # the sensor is as large as before


def test_a_crop_that_is_not_on_the_sensor_is_not_taken(camera):
    camera.set_region_of_interest(1400, 1000, 800, 200)
    camera.set_region_of_interest(3000, 0, 800, 200)
    assert camera.get_region_of_interest() == (1400, 1000, 800, 200)


def test_brightness_follows_the_exposure_and_the_gain_up_to_full_scale(camera):
    camera.connect(lambda: [IN_FOCUS])
    at_default = _level(_frame(camera))
    camera.set_exposure_time(control._def.FOCUS_CAMERA_EXPOSURE_TIME_MS / 2)
    assert _level(_frame(camera)) == pytest.approx(at_default / 2, rel=0.03)
    camera.set_analog_gain(control._def.FOCUS_CAMERA_ANALOG_GAIN + 6)  # dB
    assert _level(_frame(camera)) == pytest.approx(at_default, rel=0.03)
    camera.set_exposure_time(control._def.FOCUS_CAMERA_EXPOSURE_TIME_MS * 5)
    assert _frame(camera).max() == 255


def test_the_noise_is_new_on_each_frame(camera):
    camera.connect(lambda: [IN_FOCUS])
    assert not np.array_equal(_frame(camera), _frame(camera))


def test_a_measurement_during_live_gets_its_own_frame(camera):
    """Live triggers from a thread of its own. A trigger that found it busy must not end with the frame before: that one
    can be from before the z move of the measurement."""
    asked = []
    drawing, go_on = threading.Event(), threading.Event()

    def reflections():
        asked.append(threading.current_thread().name)
        if len(asked) == 1:
            drawing.set()
            assert go_on.wait(5)
        return [IN_FOCUS] if threading.current_thread().name == "measurement" else []

    camera.connect(reflections)
    frames = []
    live = threading.Thread(target=camera.send_trigger, name="live", daemon=True)
    measurement = threading.Thread(target=lambda: frames.append(_frame(camera)), name="measurement", daemon=True)
    live.start()
    assert drawing.wait(5)
    measurement.start()
    measurement.join(0.3)
    go_on.set()
    measurement.join(5)
    live.join(5)
    assert not measurement.is_alive()
    assert frames[0].max() > 100


def test_the_main_simulated_camera_is_the_one_it_was():
    config = squid.config.get_autofocus_camera_config()
    camera = squid.camera.utils.get_camera(config, simulated=True)
    assert type(camera) is squid.camera.utils.SimulatedCamera
    np.random.seed(3)
    camera.send_trigger()
    frame = camera.read_frame()
    np.random.seed(3)
    expected = np.random.randint(255, size=(1080, 1920), dtype=np.uint8)
    expected[540 - 99 : 540 + 100, 960 - 99 : 960 + 100] = 200
    assert np.array_equal(frame, expected)
