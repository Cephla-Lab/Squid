"""The newest camera frame as a small picture for a web page."""

import threading
from typing import Optional, Tuple

import cv2
import numpy as np

import control._def
from control import utils

PICTURE_SIDE = 900  # px, the longer side
SHARPNESS_SIDE = 1024  # px of the camera, in the middle of the frame


def sharpness(image: np.ndarray) -> float:
    """How sharp the middle of a frame is, by the focus measure Squid is set to. Smoothed over a pixel first, so
    that it follows the sample and not the camera's noise."""
    middle = utils.crop_image(image, SHARPNESS_SIDE, SHARPNESS_SIDE)
    return float(
        utils.calculate_focus_measure(cv2.GaussianBlur(middle, (0, 0), 1.5), control._def.FOCUS_MEASURE_OPERATOR)
    )


def to_jpeg(image: np.ndarray) -> bytes:
    """Small, with the contrast stretched between its darkest and brightest parts."""
    height, width = image.shape[:2]
    scale = min(1.0, PICTURE_SIDE / max(height, width))
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    small = cv2.resize(image, size, interpolation=cv2.INTER_AREA).astype(np.float32)
    low, high = np.percentile(small, (1, 99.8))
    small = np.clip((small - low) * (255.0 / max(high - low, 1.0)), 0, 255).astype(np.uint8)
    if small.ndim == 3:
        small = cv2.cvtColor(small, cv2.COLOR_RGB2BGR)
    ok, jpeg = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        raise RuntimeError("the picture could not be encoded")
    return jpeg.tobytes()


class LivePicture:
    """Keeps the camera's newest frame. The camera's thread only stores it; the work is done when it is asked for."""

    def __init__(self, camera):
        self._new = threading.Condition()
        self._frame = None
        self._number = 0
        self._camera = camera
        self._callback_id = camera.add_frame_callback(self._on_frame)

    def close(self) -> None:
        self._camera.remove_frame_callback(self._callback_id)

    def _on_frame(self, camera_frame) -> None:
        with self._new:
            self._frame, self._number = camera_frame.frame, self._number + 1
            self._new.notify_all()

    def newer_than(self, number: int, timeout_s: float) -> Optional[Tuple[int, np.ndarray]]:
        """(number, frame) of the newest frame if it is not the one of that number; else the next one, or None."""
        with self._new:
            if not self._new.wait_for(lambda: self._number and self._number != number, timeout=timeout_s):
                return None
            return self._number, self._frame
