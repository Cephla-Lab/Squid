"""Finding the focus from the images: a coarse sweep in Z, then a fine one around its best plane.

No hardware here: the caller gives a function that moves to a height and returns how sharp the image is there.
"""

import math
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

# The sharpest plane must be this much sharper than the sweep's typical one. An empty field, or noise, is about as
# sharp everywhere, and the best plane of such a sweep is chance.
LEAST_PEAK = 1.15
WAVELENGTH_UM = 0.55


@dataclass(frozen=True)
class FocusSearch:
    z_um: Optional[float]  # None: no focus found
    reason: str  # why not, for a person to read
    curve: List[Tuple[float, float]] = field(default_factory=list)  # (z in um, sharpness), by height


def depth_of_field_um(na: float, pixel_size_um: float) -> float:
    """How far an image stays sharp in Z: the usual sum of the wave and the pixel term, in air."""
    return WAVELENGTH_UM / na**2 + pixel_size_um / na


def heights(low_um: float, high_um: float, step_um: float) -> List[float]:
    """From low to high, upwards, both ends included, at most step apart."""
    n = max(1, math.ceil((high_um - low_um) / step_um - 1e-9))
    return [low_um + (high_um - low_um) * i / n for i in range(n + 1)]


def search_focus(
    sharpness_at: Callable[[float], float], low_um: float, high_um: float, depth_of_field: float
) -> FocusSearch:
    """The height between low and high with the sharpest image.

    Refused, with the reason, where the sweep has no clear peak or has it at an end: the focus may then lie outside.
    """
    coarse_step = min(max(4 * depth_of_field, 1.0), (high_um - low_um) / 8)
    coarse = [(z, sharpness_at(z)) for z in heights(low_um, high_um, coarse_step)]
    best = max(range(len(coarse)), key=lambda i: coarse[i][1])
    typical = sorted(s for _, s in coarse)[len(coarse) // 2]
    if not coarse[best][1] > LEAST_PEAK * typical:
        return FocusSearch(None, "no height was clearly sharper than the others: is there a sample here?", coarse)
    if best in (0, len(coarse) - 1):
        where = "below" if best == 0 else "above"
        return FocusSearch(
            None, f"the image was still getting sharper at the end of the search: look {where} it", coarse
        )

    fine = [
        (z, sharpness_at(z)) for z in heights(coarse[best - 1][0], coarse[best + 1][0], max(depth_of_field / 2, 0.1))
    ]
    curve = sorted(coarse + fine)
    i = max(range(len(fine)), key=lambda k: fine[k][1])
    z = fine[i][0]
    if 0 < i < len(fine) - 1:  # the top of the parabola through the best plane and its neighbours
        below, at, above = fine[i - 1][1], fine[i][1], fine[i + 1][1]
        bend = below - 2 * at + above
        if bend < 0:
            z += (fine[i + 1][0] - fine[i][0]) * 0.5 * (below - above) / bend
    return FocusSearch(z, "", curve)
