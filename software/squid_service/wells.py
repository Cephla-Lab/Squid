"""Well-name parsing and GUI-consistent well-center coordinates.

A well's stage position comes from the one well -> stage transform
(control/core/plate_transform.py), the same one ScanCoordinates and the control
server use: per-axis pitch, the holder's rotation, and WELLPLATE_OFFSET unless
the format's A1 was measured on this machine.
"""

import re
from typing import List, Tuple

import control._def  # module import: plate formats are runtime-modifiable
from control.core.plate_transform import plate_transform_for

_WELL_RE = re.compile(r"^([A-Za-z]+)(\d+)$")

# The largest plate has 1536 wells. A range is refused before its names are built when it asks for more: whether
# each well is on the plate in use is checked later, name by name, and "A1:A1000000000" would never get there.
MOST_WELLS_IN_A_RANGE = 1536


def row_to_index(row: str) -> int:
    index = 0
    for char in row.upper():
        index = index * 26 + (ord(char) - ord("A") + 1)
    return index - 1


def index_to_row(index: int) -> str:
    index += 1
    row = ""
    while index > 0:
        index -= 1
        row = chr(index % 26 + ord("A")) + row
        index //= 26
    return row


def _parse_one(token: str) -> Tuple[int, int]:
    match = _WELL_RE.match(token.strip())
    if not match:
        raise ValueError(f"Invalid well name: {token!r}")
    return row_to_index(match.group(1)), int(match.group(2)) - 1


def parse_well_names(wells: str) -> List[str]:
    if not wells or not wells.strip():
        raise ValueError("Empty well selection")
    names: List[str] = []
    for part in wells.split(","):
        part = part.strip()
        if ":" in part:
            start, _, end = part.partition(":")
            r0, c0 = _parse_one(start)
            r1, c1 = _parse_one(end)
            if r1 < r0 or c1 < c0:
                raise ValueError(f"Range end before start: {part!r}")
            if (r1 - r0 + 1) * (c1 - c0 + 1) > MOST_WELLS_IN_A_RANGE:
                raise ValueError(f"Range {part!r} has more wells than any plate ({MOST_WELLS_IN_A_RANGE})")
            for r in range(r0, r1 + 1):
                for c in range(c0, c1 + 1):
                    names.append(f"{index_to_row(r)}{c + 1}")
        else:
            r, c = _parse_one(part)
            names.append(f"{index_to_row(r)}{c + 1}")
    return names


def well_center_mm(well_name: str, wellplate_format: str) -> Tuple[float, float]:
    """Stage position (x_mm, y_mm) of the centre of a well of the named plate format.

    Raises ValueError for a name that is not a well, a well outside the plate, or an unknown format.
    """
    row_idx, col_idx = _parse_one(well_name)
    settings = control._def.get_wellplate_settings(wellplate_format)
    rows = int(settings["rows"])
    cols = int(settings["cols"])
    if not (0 <= row_idx < rows and 0 <= col_idx < cols):
        raise ValueError(f"Well {well_name!r} outside {rows}x{cols} plate")
    return plate_transform_for(wellplate_format).well_center_mm(row_idx, col_idx)
