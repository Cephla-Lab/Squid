"""The simulated focus camera of laser autofocus: it shows the reflections of a coverslip instead of noise."""

import time
from typing import Callable, List, Optional, Sequence, Tuple

import numpy as np

import control._def
from squid.abc import CameraFrame
from squid.camera.utils import SimulatedCamera
from squid.config import CameraConfig, CameraPixelFormat
from squid.laser_af_optics import Spot

# Of a frame without light, and of the light: as on recorded frames of the real camera
_BACKGROUND_COUNTS = 1.0
_READ_NOISE_COUNTS = 0.3
_ELECTRONS_AT_FULL_SCALE = 14000
_FULL_SCALE = 255


class SimulatedFocusCamera(SimulatedCamera):
    """A monochrome 8 bit camera. Until connect() its frames are black, without noise: then there is nothing in them
    that any setting of the spot detection could take for a spot."""

    def __init__(self, config: CameraConfig):
        self._reflections: Optional[Callable[[], List[Spot]]] = None
        self._sensor = (
            int(control._def.SIMULATED_LASER_AF_SENSOR_WIDTH),
            int(control._def.SIMULATED_LASER_AF_SENSOR_HEIGHT),
        )
        self._rng = np.random.default_rng()
        # Drawing this much noise takes longer than an exposure: a frame takes its noise from somewhere in this.
        self._noise = self._rng.standard_normal(self._sensor[0] * self._sensor[1] + 2**16, dtype=np.float32)
        super().__init__(config, hw_trigger_fn=None, hw_set_strobe_delay_ms_fn=None)

    def connect(self, reflections: Callable[[], List[Spot]]) -> None:
        """reflections: asked at each frame for the spots on the sensor then."""
        self._reflections = reflections

    def get_resolution(self) -> Tuple[int, int]:
        return self._sensor

    def get_pixel_size_unbinned_um(self) -> float:
        return control._def.SIMULATED_LASER_AF_PIXEL_SIZE_UM

    def get_pixel_size_binned_um(self) -> float:
        return self.get_pixel_size_unbinned_um()

    def get_binning_options(self) -> Sequence[Tuple[int, int]]:
        return [(1, 1)]

    def get_exposure_limits(self) -> Tuple[float, float]:
        return 0.05, 1000

    def get_available_pixel_formats(self) -> Sequence[CameraPixelFormat]:
        return [CameraPixelFormat.MONO8]

    def set_region_of_interest(self, offset_x: int, offset_y: int, width: int, height: int):
        sensor_width, sensor_height = self.get_resolution()
        on_the_sensor = 0 <= offset_x <= sensor_width - width and 0 <= offset_y <= sensor_height - height
        if not on_the_sensor or width <= 0 or height <= 0:
            self._log.error(f"The region {(offset_x, offset_y, width, height)} is not on the sensor, not taken")
            return
        super().set_region_of_interest(offset_x, offset_y, width, height)

    def send_trigger(self, illumination_time: Optional[float] = None):
        """Waits for a frame that is being taken, as of the live view. The base class drops the trigger then, and
        whoever triggers and reads would get the frame before it, from before its z move."""
        with self._trigger_lock:
            super().send_trigger(illumination_time)

    def _next_frame(self):
        self._frame_id += 1
        self._current_frame = CameraFrame(
            frame_id=self._frame_id,
            timestamp=time.time(),
            frame=self._process_raw_frame(
                self._black() if self._reflections is None else self._draw(self._reflections())
            ),
            frame_format=self.get_frame_format(),
            frame_pixel_format=self.get_pixel_format(),
        )
        self._propogate_frame(self._current_frame)

    def _black(self) -> np.ndarray:
        return np.zeros((self._roi[3], self._roi[2]), dtype=np.uint8)

    def _draw(self, spots: List[Spot]) -> np.ndarray:
        left, top, width, height = self._roi
        pixel_um = self.get_pixel_size_unbinned_um()
        x_um = (np.arange(left, left + width, dtype=np.float32) - self._sensor[0] / 2) * pixel_um
        y_um = (np.arange(top, top + height, dtype=np.float32) - self._sensor[1] / 2) * pixel_um

        # The level in focus is for the shipped exposure and gain (dB), with every objective.
        brightness = (self._exposure_time_ms / control._def.FOCUS_CAMERA_EXPOSURE_TIME_MS) * 10 ** (
            (self._analog_gain - control._def.FOCUS_CAMERA_ANALOG_GAIN) / 20
        )
        in_focus_counts = _FULL_SCALE * control._def.SIMULATED_LASER_AF_IN_FOCUS_PERCENT / 100 * brightness

        light = np.zeros((height, width), dtype=np.float32)
        for spot in spots:
            across = np.exp(-2 * (y_um / spot.radius_y_um) ** 2)
            along = in_focus_counts * spot.peak * np.exp(-2 * ((x_um - spot.x_um) / spot.radius_x_um) ** 2)
            light += np.outer(across, along)

        start = self._rng.integers(len(self._noise) - light.size)
        noise = self._noise[start : start + light.size].reshape(light.shape)
        sigma = np.sqrt(light * (_FULL_SCALE / _ELECTRONS_AT_FULL_SCALE) + _READ_NOISE_COUNTS**2)
        return np.clip(np.rint(light + _BACKGROUND_COUNTS + sigma * noise), 0, _FULL_SCALE).astype(np.uint8)
