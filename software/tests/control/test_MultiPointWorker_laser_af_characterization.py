"""Laser AF characterization mode saves one focus-camera image per z level, next to that z level's images.

The image is diagnostic. A focus camera that gives no frame for one of them (get_image() returns None) used to end
the acquisition: the None went to imageio, which raised "Image is not numeric, but NoneType".
"""

import os
from unittest.mock import MagicMock

import imageio.v3 as iio
import numpy as np

import squid.abc
from control.core.multi_point_worker import MultiPointWorker

POS = squid.abc.Pos(x_mm=10.0, y_mm=20.0, z_mm=1.0, theta_rad=None)
FILE_ID = "manual_97_7"


def _worker(focus_camera_frame):
    w = MultiPointWorker.__new__(MultiPointWorker)
    w.laser_auto_focus_controller = MagicMock()
    w.laser_auto_focus_controller.characterization_mode = True
    w.laser_auto_focus_controller.get_image.return_value = focus_camera_frame
    w._log = MagicMock()
    return w


def test_a_z_level_whose_focus_camera_frame_is_missing_goes_on_without_that_image(tmp_path):
    w = _worker(None)

    assert w._begin_z_level("manual", str(tmp_path), 97, 7, FILE_ID, POS) == POS

    assert os.listdir(tmp_path) == []
    warnings = [str(c) for c in w._log.warning.call_args_list]
    assert any(FILE_ID in warning for warning in warnings), "the warning names the z level that has no image"


def test_the_focus_camera_frame_is_saved_under_the_z_levels_file_id(tmp_path):
    frame = np.arange(64, dtype=np.uint8).reshape(8, 8)
    w = _worker(frame)

    assert w._begin_z_level("manual", str(tmp_path), 97, 7, FILE_ID, POS) == POS

    assert os.listdir(tmp_path) == [FILE_ID + "_laser af camera.bmp"]
    assert np.array_equal(iio.imread(tmp_path / (FILE_ID + "_laser af camera.bmp")), frame)
    w._log.warning.assert_not_called()
