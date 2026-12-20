"""Make a plate run folder with made-up, cell-like images, to try the plate viewer without a microscope.

    python tools/make_demo_plate_run.py OUT_FOLDER [--wells B2:D6] [--plate 96] [--fovs 2] [--channels 3]
                                        [--nz 5] [--nt 3] [--size 1024] [--interval 0.2] [--no-previews]
    python -m control.plate_viewer OUT_FOLDER

The folder is what Squid writes for a Select Wells run with Zarr saving: acquisition.yaml, a folder per time
point, plate.ome.zarr (written with Squid's own ZarrWriter) and .done at the end. With --interval the planes
arrive that many seconds apart, as in a run that is going on, so the viewer can be watched following it.
--no-previews leaves out the previews of every stack (its middle plane and its max projection, 8 times
smaller), as in a run saved before Squid wrote those.
Run from Squid's software folder.
"""

import argparse
import os
import sys
import time

import numpy as np
import yaml
from scipy.ndimage import gaussian_filter

CHANNELS = [
    ("Fluorescence 405 nm Ex", "#20ADF8"),
    ("Fluorescence 488 nm Ex", "#1FFF00"),
    ("Fluorescence 561 nm Ex", "#FFCF00"),
    ("Fluorescence 638 nm Ex", "#FF0000"),
]
PLATES = {96: (8, 12, 9.0, 14.38, 11.24), 384: (16, 24, 4.5, 12.13, 8.99)}  # rows, columns, pitch, A1 x, A1 y (mm)
PIXEL_SIZE_UM = 0.376
DZ_UM = 1.5


def row_name(index: int) -> str:
    name = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        name = chr(ord("A") + rem) + name
    return name


def row_index(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - ord("A") + 1)
    return n - 1


def parse_wells(spec: str):
    """ "B2:D6" -> [(row, column), ...] row by row; "B2" alone is one well."""

    def one(text):
        letters = "".join(ch for ch in text if ch.isalpha())
        digits = "".join(ch for ch in text if ch.isdigit())
        return row_index(letters), int(digits) - 1

    first, _, last = spec.partition(":")
    r0, c0 = one(first)
    r1, c1 = one(last or first)
    return [(r, c) for r in range(min(r0, r1), max(r0, r1) + 1) for c in range(min(c0, c1), max(c0, c1) + 1)]


def base_images(rng, size: int, n_channels: int):
    """One in-focus picture per channel for a FOV: nuclei, cytoplasm, small spots, cell outlines."""
    scale = size / 1024.0
    n_cells = int(rng.integers(25, 60))
    ys, xs = rng.integers(0, size, n_cells), rng.integers(0, size, n_cells)
    bright = rng.uniform(0.5, 1.0, n_cells)
    points = np.zeros((size, size), np.float32)
    np.add.at(points, (ys, xs), bright)

    def blobs(sigma_px, peak):
        img = gaussian_filter(points, sigma_px * scale, mode="constant")
        return img * (peak / max(float(img.max()), 1e-6))

    images = [blobs(11, 3200.0), blobs(26, 1500.0)]
    spots = np.zeros((size, size), np.float32)
    n_spots = int(rng.integers(120, 260))
    spots[rng.integers(0, size, n_spots), rng.integers(0, size, n_spots)] = rng.uniform(0.4, 1.0, n_spots)
    spots = gaussian_filter(spots, max(1.2 * scale, 0.8), mode="constant")
    images.append(spots * (5200.0 / max(float(spots.max()), 1e-6)))
    wide, narrow = blobs(30, 1.0), blobs(22, 1.0)
    rings = np.clip(wide / max(float(wide.max()), 1e-6) - 0.8 * narrow / max(float(narrow.max()), 1e-6), 0, None)
    images.append(rings * (2400.0 / max(float(rings.max()), 1e-6)))
    return images[:n_channels]


def plane(rng, base, z: int, nz: int, t: int) -> np.ndarray:
    """The picture at z plane z and time point t: out of focus away from the middle, a little brighter with time."""
    defocus = abs(z - (nz - 1) / 2.0)
    img = gaussian_filter(base, 0.6 + 2.2 * defocus) if defocus else base
    img = img * (1.0 + 0.12 * t) / (1.0 + 0.25 * defocus)
    img = img + 210.0
    img = img + rng.normal(0.0, 1.0, img.shape).astype(np.float32) * (6.0 + np.sqrt(img) * 0.6)
    return np.clip(img, 1, 65535).astype(np.uint16)


def write_yaml(out, name, wells, fov_positions, n_channels, nz, nt, plate):
    rows, cols, _, _, _ = PLATES[plate]
    regions = []
    for well, positions in zip(wells, fov_positions):
        cx = sum(p[0] for p in positions) / len(positions)
        cy = sum(p[1] for p in positions) / len(positions)
        regions.append(
            {
                "name": well,
                "center_mm": [cx, cy, 1.0],
                "shape": "Square",
                "fovs": [[x, y, 1.0] for x, y in positions],
            }
        )
    data = {
        "acquisition": {"experiment_id": name, "widget_type": "wellplate", "xy_mode": "Select Wells"},
        "objective": {"name": "20x", "magnification": 20.0, "pixel_size_um": PIXEL_SIZE_UM},
        "sample": {"wellplate_format": f"{plate} well plate"},
        "z_stack": {"nz": nz, "delta_z_mm": DZ_UM / 1000.0, "config": "FROM BOTTOM", "order": "CHANNEL FIRST"},
        "time_series": {"nt": nt, "delta_t_s": 0.0},
        "channels": [{"name": n, "enabled": True, "display_color": c} for n, c in CHANNELS[:n_channels]],
        "wellplate_scan": {"scan_size_mm": 0.0, "overlap_percent": 10.0, "regions": regions},
        "plate": {"num_rows": rows, "num_cols": cols},
    }
    with open(os.path.join(out, "acquisition.yaml"), "w", encoding="utf-8") as f:
        f.write(f"# Acquisition Parameters - {name} (made-up demo images)\n\n")
        yaml.dump(data, f, default_flow_style=False, sort_keys=False)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Make a plate run folder with made-up images.")
    parser.add_argument("out", help="the run folder to make (must not exist, or be empty)")
    parser.add_argument("--wells", default="B2:D6", help='a rectangle of wells, e.g. "B2:G11" (default B2:D6)')
    parser.add_argument("--plate", type=int, choices=sorted(PLATES), default=96)
    parser.add_argument("--fovs", type=int, default=2, help="FOVs per well along each side (2 gives 2 x 2)")
    parser.add_argument("--channels", type=int, default=3, choices=(1, 2, 3, 4))
    parser.add_argument("--nz", type=int, default=5)
    parser.add_argument("--nt", type=int, default=3)
    parser.add_argument("--size", type=int, default=1024, help="frame width and height in pixels")
    parser.add_argument("--interval", type=float, default=0.0, help="seconds between planes (0: as fast as possible)")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--no-previews", action="store_true", help="planes only, as Squid saved runs before")
    args = parser.parse_args(argv)

    out = os.path.abspath(args.out)
    if os.path.isdir(out) and os.listdir(out):
        print(f"{out} is not empty; give a new folder.")
        return 2
    os.makedirs(out, exist_ok=True)
    if os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    try:
        from control.core.zarr_writer import (
            ZarrAcquisitionConfig,
            ZarrWriter,
            write_plate_metadata,
            write_well_metadata,
        )
    except ImportError as e:
        print(f"Run this from Squid's software folder, in Squid's Python environment ({e})")
        return 2

    rows, cols, pitch, a1_x, a1_y = PLATES[args.plate]
    cells = [(r, c) for r, c in parse_wells(args.wells) if r < rows and c < cols]
    wells = [f"{row_name(r)}{c + 1}" for r, c in cells]
    fov_pitch = args.size * PIXEL_SIZE_UM / 1000.0 * 0.9
    offsets = [(i - (args.fovs - 1) / 2.0) * fov_pitch for i in range(args.fovs)]
    fov_positions = [
        [(a1_x + pitch * c + dx, a1_y + pitch * r + dy) for dy in offsets for dx in offsets] for r, c in cells
    ]
    name = os.path.basename(out)
    write_yaml(out, name, wells, fov_positions, args.channels, args.nz, args.nt, args.plate)

    plate_dir = os.path.join(out, "plate.ome.zarr")
    row_names = sorted({row_name(r) for r, _ in cells}, key=row_index)
    col_numbers = sorted({c + 1 for _, c in cells})
    write_plate_metadata(plate_dir, row_names, col_numbers, [(row_name(r), c + 1) for r, c in cells], plate_name=name)
    n_fovs = args.fovs * args.fovs
    total = len(wells) * n_fovs * args.channels * args.nz * args.nt
    print(
        f"{len(wells)} wells x {n_fovs} FOVs x {args.channels} channels x {args.nz} z x {args.nt} time points = {total} planes"
    )

    rng = np.random.default_rng(args.seed)
    bases, writers = {}, {}
    channel_names = [n for n, _ in CHANNELS[: args.channels]]
    channel_colors = [c for _, c in CHANNELS[: args.channels]]
    written = 0
    started = time.time()
    try:
        for t in range(args.nt):
            os.makedirs(os.path.join(out, str(t)), exist_ok=True)
            for (r, c), well in zip(cells, wells):
                well_dir = os.path.join(plate_dir, row_name(r), str(c + 1))
                if t == 0:
                    write_well_metadata(well_dir, list(range(n_fovs)))
                for fov in range(n_fovs):
                    key = (well, fov)
                    if key not in bases:
                        bases[key] = base_images(rng, args.size, args.channels)
                        config = ZarrAcquisitionConfig(
                            output_path=os.path.join(well_dir, str(fov), "0"),
                            shape=(args.nt, args.channels, args.nz, args.size, args.size),
                            dtype=np.dtype(np.uint16),
                            pixel_size_um=PIXEL_SIZE_UM,
                            z_step_um=DZ_UM,
                            channel_names=channel_names,
                            channel_colors=channel_colors,
                            previews=not args.no_previews,
                        )
                        writers[key] = ZarrWriter(config)
                        writers[key].initialize()
                    for z in range(args.nz):
                        for ch in range(args.channels):
                            writers[key].write_frame(plane(rng, bases[key][ch], z, args.nz, t), t=t, c=ch, z=z)
                            written += 1
                            if args.interval:
                                time.sleep(args.interval)
                print(f"\rtime point {t + 1}/{args.nt}  well {well}  {written}/{total} planes", end="", flush=True)
            with open(os.path.join(out, str(t), ".done"), "w"):
                pass
    except KeyboardInterrupt:
        print("\ninterrupted: the run is left as an aborted one")
    finally:
        for writer in writers.values():
            writer.finalize()
        with open(os.path.join(out, ".done"), "w"):
            pass
    print(f"\n{written} planes in {time.time() - started:.0f} s: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
