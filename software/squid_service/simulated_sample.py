"""A plate of cells for the simulated microscope: what the cameras see depends on where the stage is.

The plate is a little tilted, the cells are sharp at one height only, and the laser autofocus spot moves with the
distance to the plate, so that finding and holding the focus can be tried without a microscope.
"""

import math
import threading

import cv2
import numpy as np

START_Z_MM = 1.0  # near the focus, as a microscope is left after the last plate
FOCUS_ABOVE_START_UM = 37.0  # the focus of the place where the sample is made, above the Z of then
TILT_UM_PER_MM = (0.5, -0.3)
CELL_SPACING_UM = 55.0
SPOT_PX_PER_UM = 2.5
SPOT_SIGMA_PX = 8.0
DRAWN_SIDE = 1042  # px: the cells are drawn at this size and enlarged, a camera frame is slow to draw


class SimulatedSample:
    def __init__(self, microscope):
        self._scope = microscope
        microscope.move_z_to(START_Z_MM)
        self._start = microscope.stage.get_pos()
        self._noise = np.random.default_rng(1)
        self._noise_lock = threading.Lock()  # the two cameras have a thread each
        microscope.camera.frame_source = self.cells
        if microscope.addons.camera_focus is not None:
            microscope.addons.camera_focus.frame_source = self.spot

    def focus_z_mm(self, x_mm: float, y_mm: float) -> float:
        tilt_um = TILT_UM_PER_MM[0] * (x_mm - self._start.x_mm) + TILT_UM_PER_MM[1] * (y_mm - self._start.y_mm)
        return self._start.z_mm + (FOCUS_ABOVE_START_UM + tilt_um) / 1000.0

    def _defocus_um(self):
        pos = self._scope.stage.get_pos()
        piezo = self._scope.addons.piezo_stage
        lifted = piezo.position - piezo._home_position_um if piezo is not None else 0.0
        return pos, (pos.z_mm - self.focus_z_mm(pos.x_mm, pos.y_mm)) * 1000.0 + lifted

    def cells(self, height: int, width: int) -> np.ndarray:
        pos, defocus_um = self._defocus_um()
        store = self._scope.objective_store
        na = float(store.objectives_dict[store.current_objective].get("NA") or 0.3)
        pixel_um = store.get_pixel_size_factor() * self._scope.camera.get_pixel_size_binned_um()
        shrink = max(height, width) / DRAWN_SIDE
        h, w, um = round(height / shrink), round(width / shrink), pixel_um * shrink
        image = np.full((h, w), 0.03, np.float32)
        left, top = pos.x_mm * 1000 - w * um / 2, pos.y_mm * 1000 - h * um / 2
        for row in range(math.floor(top / CELL_SPACING_UM), math.ceil((top + h * um) / CELL_SPACING_UM) + 1):
            for col in range(math.floor(left / CELL_SPACING_UM), math.ceil((left + w * um) / CELL_SPACING_UM) + 1):
                here = np.random.default_rng((row & 0xFFFFFFFF, col & 0xFFFFFFFF)).random(5)
                centre = (
                    int(((col + here[0]) * CELL_SPACING_UM - left) / um),
                    int(((row + here[1]) * CELL_SPACING_UM - top) / um),
                )
                axes = (max(1, int((5 + 5 * here[2]) / um)), max(1, int((5 + 3 * here[3]) / um)))
                cv2.ellipse(image, centre, axes, 180 * here[4], 0, 360, 0.3 + 0.4 * float(here[2]), -1, cv2.LINE_AA)
        blur_px = abs(defocus_um) * math.tan(math.asin(min(na, 0.95))) / 2 / um
        if blur_px > 0.2:
            image = cv2.GaussianBlur(image, (0, 0), min(blur_px, 60.0))
        image = cv2.resize(image, (width, height), interpolation=cv2.INTER_LINEAR)
        return image + self._read_noise(height, width)

    def spot(self, height: int, width: int) -> np.ndarray:
        """Two reflections of the laser beam, side by side, as Squid's autofocus expects them."""
        _, defocus_um = self._defocus_um()
        x = np.arange(width, dtype=np.float32) - width / 2 - defocus_um * SPOT_PX_PER_UM
        y = np.arange(height, dtype=np.float32) - height / 2
        across = np.exp(-((x / SPOT_SIGMA_PX) ** 2) / 2) + 0.7 * np.exp(-(((x - 100) / SPOT_SIGMA_PX) ** 2) / 2)
        return 0.8 * np.outer(np.exp(-((y / SPOT_SIGMA_PX) ** 2) / 2), across) + self._read_noise(height, width)

    def _read_noise(self, height: int, width: int) -> np.ndarray:
        """A tile of noise, at a new place each time: noise for every pixel would take longer than the exposure."""
        with self._noise_lock:
            tile = self._noise.normal(0.0, 0.003, (256, 256)).astype(np.float32)
        return np.tile(tile, (height // 256 + 1, width // 256 + 1))[:height, :width]
