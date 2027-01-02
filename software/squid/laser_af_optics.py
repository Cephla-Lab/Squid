"""The optics of laser autofocus, for its simulation. No camera, no microscope, no window.

A collimated laser beam enters the objective beside its axis, so it reaches the sample at an angle. The two surfaces of the
coverslip reflect it, and a lens forms an image of each reflection on the focus camera. When z changes, a reflection
moves sideways over the camera, and widens.

- f is the focal length of the objective (its tube lens over its magnification), h the offset of the beam from the axis,
  n the index of the immersion medium. The beam's angle a is n sin a = h / f.
- F is the focal length of the camera's lens. A surface that is d from focus puts its spot at x = 2 F/f tan(a) d.
- In focus the spot is as small as the camera's lens makes it, for every objective. Out of focus it widens, more along x
  than along y.
- The brightness of a spot is relative to the sample surface in focus. The glass / air surface reflects ten times more than the
  glass / water surface: with a dry objective the other surface is the brighter one.

Beams are Gaussian, and their radii are at 1/e^2 of the peak.
"""

import dataclasses
import math
from typing import Callable, List, Optional

# Refractive indices at 850 nm
IMMERSION_INDEX = {"air": 1.0, "water": 1.329, "silicone oil": 1.40, "oil": 1.51}
_COVERSLIP_INDEX = 1.515
_SAMPLE_INDEX = IMMERSION_INDEX["water"]  # above the coverslip


@dataclasses.dataclass(frozen=True)
class LaserAFOptics:
    """The laser autofocus module, and the coverslip."""

    beam_offset_mm: float = 2.0
    camera_lens_mm: float = 50.0
    beam_diameter_mm: float = 0.98
    wavelength_nm: float = 850.0
    coverslip_um: float = 170.0


@dataclasses.dataclass(frozen=True)
class Objective:
    magnification: float
    na: float
    tube_lens_f_mm: float
    immersion: str  # a key of IMMERSION_INDEX


@dataclasses.dataclass(frozen=True)
class Spot:
    """A reflection on the focus camera: where it is along x from the middle of the sensor, its size, and its peak
    brightness relative to the sample surface in focus."""

    x_um: float
    radius_x_um: float
    radius_y_um: float
    peak: float


def _reflected(index_from: float, index_to: float, sine: float) -> float:
    """The part of unpolarised light that an interface reflects. sine: of the angle on the side it comes from."""
    sine_beyond = index_from * sine / index_to
    if sine_beyond >= 1:
        return 1.0  # total reflection
    cosine, cosine_beyond = math.sqrt(1 - sine**2), math.sqrt(1 - sine_beyond**2)
    s = (index_from * cosine - index_to * cosine_beyond) / (index_from * cosine + index_to * cosine_beyond)
    p = (index_from * cosine_beyond - index_to * cosine) / (index_from * cosine_beyond + index_to * cosine)
    return (s**2 + p**2) / 2


def reflections(optics: LaserAFOptics, objective: Objective, z_um: float) -> List[Spot]:
    """The spots of the sample surface and of the other surface of the coverslip, in this order.

    Args:
        z_um: Where z is, from where the sample surface is in focus. Up (toward the sample) is positive.

    Returns:
        The two spots; none when the beam misses the opening of the objective.
    """
    f_mm = objective.tube_lens_f_mm / objective.magnification
    index = IMMERSION_INDEX[objective.immersion]
    aperture = optics.beam_offset_mm / f_mm  # n sin(angle), in each medium
    if aperture >= min(objective.na, index):
        return []

    sine, glass_sine = aperture / index, aperture / _COVERSLIP_INDEX
    cosine, glass_cosine = math.sqrt(1 - sine**2), math.sqrt(1 - glass_sine**2)
    other_surface = _reflected(index, _COVERSLIP_INDEX, sine)
    # the light of the sample surface goes through the other surface twice
    sample_surface = _reflected(_COVERSLIP_INDEX, _SAMPLE_INDEX, glass_sine) * (1 - other_surface) ** 2

    beam_radius_mm = optics.beam_diameter_mm / 2
    onto_camera = 2 * optics.camera_lens_mm / f_mm
    in_focus_um = optics.wavelength_nm / 1000 * optics.camera_lens_mm / (math.pi * beam_radius_mm)

    def spot(glass_um: float, reflected: float) -> Spot:
        """Of a surface that the light reaches through this much less glass than the sample surface."""
        shift_um = z_um * sine / cosine + glass_um * glass_sine / glass_cosine
        defocus_x = z_um / (index * f_mm * cosine**3) + glass_um / (_COVERSLIP_INDEX * f_mm * glass_cosine**3)
        defocus_y = z_um / (index * f_mm * cosine) + glass_um / (_COVERSLIP_INDEX * f_mm * glass_cosine)
        radius_x_um = math.hypot(in_focus_um, onto_camera * beam_radius_mm * defocus_x)
        radius_y_um = math.hypot(in_focus_um, onto_camera * beam_radius_mm * defocus_y)
        peak = reflected / sample_surface * in_focus_um**2 / (radius_x_um * radius_y_um)
        return Spot(onto_camera * shift_um, radius_x_um, radius_y_um, peak)

    return [spot(0.0, sample_surface), spot(optics.coverslip_um, other_surface)]


class LaserAFScene:
    """A coverslip on a simulated microscope: the reflections at the moment they are asked for.

    The sample is in focus where z is when a frame is first taken with the AF laser on, and stays there, for every
    objective. From there it rises along x by the tilt, so that an acquisition has something to correct.
    """

    def __init__(
        self,
        *,
        z_um: Callable[[], float],
        x_mm: Callable[[], float],
        laser_is_on: Callable[[], bool],
        objective: Callable[[], Objective],
        optics: Callable[[], LaserAFOptics],
        tilt_um_per_mm: Callable[[], float],
    ):
        self._z_um = z_um
        self._x_mm = x_mm
        self._laser_is_on = laser_is_on
        self._objective = objective
        self._optics = optics
        self._tilt_um_per_mm = tilt_um_per_mm
        self._in_focus_z_um: Optional[float] = None  # at x = _in_focus_x_mm
        self._in_focus_x_mm = 0.0

    def reflections(self) -> List[Spot]:
        if not self._laser_is_on():
            return []
        z_um, x_mm = self._z_um(), self._x_mm()
        if self._in_focus_z_um is None:
            self._in_focus_z_um, self._in_focus_x_mm = z_um, x_mm
        sample_z_um = self._in_focus_z_um + self._tilt_um_per_mm() * (x_mm - self._in_focus_x_mm)
        return reflections(self._optics(), self._objective(), z_um - sample_z_um)
