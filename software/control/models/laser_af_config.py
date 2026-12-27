"""
Laser autofocus configuration models.

These models define per-objective laser autofocus settings, including
calibration data and detection parameters.
"""

import base64
from typing import List, Optional

import numpy as np
from pydantic import BaseModel, Field, model_validator

import control._def as _def
from control._def import SpotDetectionMode, SpotDetector


class LaserAFConfig(BaseModel):
    """
    Laser autofocus configuration (per objective, YAML format).

    Stores calibration data, detection parameters, and reference images
    for the laser autofocus system.
    """

    version: int = Field(1, description="Configuration format version")

    # Crop region
    x_offset: float = Field(0, description="X offset for crop region")
    y_offset: float = Field(0, description="Y offset for crop region")
    width: int = Field(default_factory=lambda: _def.LASER_AF_CROP_WIDTH, description="Width of crop region")
    height: int = Field(default_factory=lambda: _def.LASER_AF_CROP_HEIGHT, description="Height of crop region")

    # Calibration
    pixel_to_um: float = Field(1.0, description="Pixels to micrometers conversion factor")
    x_reference: Optional[float] = Field(None, description="X reference position")
    has_reference: bool = Field(False, description="Whether a reference image exists")
    calibration_timestamp: str = Field("", description="Timestamp of last calibration")
    pixel_to_um_calibration_distance: float = Field(
        default_factory=lambda: _def.PIXEL_TO_UM_CALIBRATION_DISTANCE,
        description="Distance used for pixel-to-um calibration",
    )

    # Detection parameters
    laser_af_range: float = Field(
        default_factory=lambda: float(_def.LASER_AF_RANGE), description="Autofocus search range in um"
    )
    laser_af_averaging_n: int = Field(
        default_factory=lambda: _def.LASER_AF_AVERAGING_N, description="Number of measurements to average"
    )
    spot_detection_mode: SpotDetectionMode = Field(
        default_factory=lambda: SpotDetectionMode(_def.LASER_AF_SPOT_DETECTION_MODE),
        description="Spot detection mode",
    )
    search_for_spot: bool = Field(
        default_factory=lambda: _def.LASER_AF_SEARCH_FOR_SPOT,
        description="Search for the spot in z when an autofocus move does not find it",
    )
    search_range_down_um: float = Field(
        default_factory=lambda: float(_def.LASER_AF_SEARCH_RANGE_DOWN_UM),
        ge=0,
        description="How far below where the move started the search goes, in um",
    )
    search_range_up_um: float = Field(
        default_factory=lambda: float(_def.LASER_AF_SEARCH_RANGE_UP_UM),
        ge=0,
        description="How far above where the move started the search goes, in um (up is toward the sample)",
    )
    displacement_success_window_pixels: float = Field(
        default_factory=lambda: float(_def.DISPLACEMENT_SUCCESS_WINDOW_PIXELS),
        description="A spot further than this from the reference x is not accepted, in pixels",
    )

    # Spot detection
    spot_crop_size: int = Field(default_factory=lambda: _def.SPOT_CROP_SIZE, description="Size of spot crop region")
    correlation_threshold: float = Field(
        default_factory=lambda: _def.CORRELATION_THRESHOLD, description="Correlation threshold"
    )
    # Not a machine default like the settings around it: a profile saved before there were two detectors names none,
    # and keeps the line profile that its reference was set with.
    spot_detector: SpotDetector = Field(
        SpotDetector.LINE_PROFILE, description="How the spots are found: line_profile or connected_components"
    )
    # Settings of the line-profile detector
    y_window: int = Field(
        default_factory=lambda: _def.LASER_AF_Y_WINDOW, description="Y window half-height for detection"
    )
    x_window: int = Field(
        default_factory=lambda: _def.LASER_AF_X_WINDOW, description="X window half-width for detection"
    )
    min_peak_width: float = Field(
        default_factory=lambda: float(_def.LASER_AF_MIN_PEAK_WIDTH), description="Minimum peak width"
    )
    min_peak_distance: float = Field(
        default_factory=lambda: float(_def.LASER_AF_MIN_PEAK_DISTANCE), description="Minimum distance between peaks"
    )
    min_peak_prominence: float = Field(
        default_factory=lambda: _def.LASER_AF_MIN_PEAK_PROMINENCE, description="Minimum peak prominence"
    )
    spot_spacing: float = Field(
        default_factory=lambda: float(_def.LASER_AF_SPOT_SPACING), description="Expected spot spacing"
    )
    filter_sigma: Optional[float] = Field(
        default_factory=lambda: _def.LASER_AF_FILTER_SIGMA, description="Gaussian filter sigma (None to disable)"
    )
    # Settings of the connected-components detector
    cc_threshold: float = Field(
        default_factory=lambda: float(_def.LASER_AF_CC_THRESHOLD),
        description="A pixel brighter than this (of 255) belongs to a region",
    )
    cc_min_area: int = Field(
        default_factory=lambda: _def.LASER_AF_CC_MIN_AREA, description="Minimum area of a spot in pixels"
    )
    cc_max_area: int = Field(
        default_factory=lambda: _def.LASER_AF_CC_MAX_AREA, description="Maximum area of a spot in pixels"
    )
    cc_row_tolerance: float = Field(
        default_factory=lambda: float(_def.LASER_AF_CC_ROW_TOLERANCE),
        description="Maximum distance of a spot from the centre row of the crop region, in pixels",
    )
    cc_max_aspect_ratio: float = Field(
        default_factory=lambda: float(_def.LASER_AF_CC_MAX_ASPECT_RATIO),
        description="Maximum of the longer side of a spot's bounding box over the shorter",
    )
    cc_filter_sigma: float = Field(
        default_factory=lambda: float(_def.LASER_AF_CC_FILTER_SIGMA),
        ge=0,
        description="Gaussian filter sigma before detection (0 to disable)",
    )

    # Camera settings
    focus_camera_exposure_time_ms: float = Field(
        default_factory=lambda: float(_def.FOCUS_CAMERA_EXPOSURE_TIME_MS),
        description="Focus camera exposure time in ms",
    )
    focus_camera_analog_gain: float = Field(
        default_factory=lambda: float(_def.FOCUS_CAMERA_ANALOG_GAIN), description="Focus camera analog gain"
    )

    # Initialization
    initialize_crop_width: int = Field(
        default_factory=lambda: _def.LASER_AF_INITIALIZE_CROP_WIDTH, description="Initial crop width"
    )
    initialize_crop_height: int = Field(
        default_factory=lambda: _def.LASER_AF_INITIALIZE_CROP_HEIGHT, description="Initial crop height"
    )

    # Reference image (base64 encoded)
    reference_image: Optional[str] = Field(None, description="Base64-encoded reference image data")
    reference_image_shape: Optional[List[int]] = Field(None, description="Shape of reference image array")
    reference_image_dtype: Optional[str] = Field(None, description="Data type of reference image array")

    model_config = {"extra": "forbid"}

    @model_validator(mode="before")
    @classmethod
    def _drop_the_success_window_in_um(cls, data):
        """Profiles saved before the window was in pixels have it in um. It was never applied."""
        if isinstance(data, dict) and "displacement_success_window_um" in data:
            data = {key: value for key, value in data.items() if key != "displacement_success_window_um"}
        return data

    def get_spot_detection_mode(self) -> SpotDetectionMode:
        """Get the SpotDetectionMode enum value."""
        return self.spot_detection_mode

    def set_spot_detection_mode(self, mode: SpotDetectionMode) -> None:
        """Set the spot detection mode from enum."""
        self.spot_detection_mode = mode

    def spot_detection_arguments(self, on_crop_region: bool = True) -> dict:
        """The detector, its parameters and its filter, as utils.find_spot_location takes them.

        Args:
            on_crop_region: The frame is the crop region, which Initialize centres on the spot. If False, the frame is
                the whole sensor or a crop of it, where the spot can be on any row.
        """
        if self.spot_detector is SpotDetector.CONNECTED_COMPONENTS:
            return {
                "detector": self.spot_detector,
                "params": {
                    "threshold": self.cc_threshold,
                    "min_area": self.cc_min_area,
                    "max_area": self.cc_max_area,
                    "row_tolerance": self.cc_row_tolerance if on_crop_region else None,
                    "max_aspect_ratio": self.cc_max_aspect_ratio,
                },
                "filter_sigma": self.cc_filter_sigma,
            }
        return {
            "detector": self.spot_detector,
            "params": {
                "y_window": self.y_window,
                "x_window": self.x_window,
                "min_peak_width": self.min_peak_width,
                "min_peak_distance": self.min_peak_distance,
                "min_peak_prominence": self.min_peak_prominence,
                "spot_spacing": self.spot_spacing,
            },
            "filter_sigma": self.filter_sigma,
        }

    @property
    def alignment_filter_sigma(self) -> Optional[float]:
        """Sigma of the Gaussian filter of the two crops that the alignment check compares, or None for no filter.

        Only with the connected-components detector, which filters its frame the same way. With the line profile
        the check compares the crops as they are, as it did before there were two detectors.
        """
        if self.spot_detector is SpotDetector.CONNECTED_COMPONENTS and self.cc_filter_sigma > 0:
            return self.cc_filter_sigma
        return None

    @property
    def reference_image_cropped(self) -> Optional[np.ndarray]:
        """Convert stored base64 data back to numpy array."""
        if self.reference_image is None:
            return None
        data = base64.b64decode(self.reference_image.encode("utf-8"))
        return np.frombuffer(data, dtype=np.dtype(self.reference_image_dtype)).reshape(self.reference_image_shape)

    def set_reference_image(self, image: Optional[np.ndarray]) -> None:
        """Convert numpy array to base64 encoded string or clear reference if None."""
        if image is None:
            self.reference_image = None
            self.reference_image_shape = None
            self.reference_image_dtype = None
            self.has_reference = False
            return
        self.reference_image = base64.b64encode(image.tobytes()).decode("utf-8")
        self.reference_image_shape = list(image.shape)
        self.reference_image_dtype = str(image.dtype)
        self.has_reference = True
