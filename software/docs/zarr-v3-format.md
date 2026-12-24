# Zarr v3 Output Format

This document describes the Zarr v3 output format for Squid acquisitions.

## Overview

Squid supports saving acquisition data in Zarr v3 format with OME-NGFF 0.5 metadata. This format provides:

- **High performance**: TensorStore backend with sharding for ~200 MB/s write speed
- **Compression options**: None, Fast (LZ4), Balanced (Zstd), Best (Zstd level 9)
- **Streaming support**: Data can be read during acquisition
- **OME-NGFF 0.5 metadata**: Standard metadata format (note: viewer support for Zarr v3 is still emerging)

## Enabling Zarr v3

Settings > Preferences > File Saving Format: **OME-Zarr 0.5** (stored as `ZARR_V3` in the config file)

Additional options:
- **Compression Level**: None (fastest), Fast (LZ4), Balanced (Zstd), Best (Zstd level 9)
- **Use 6D FOV dimension (not OME-Zarr)**: Combine all FOVs in a region into a single 6D array (non-standard; OME-Zarr readers cannot open it)

## Output Structures

### HCS (Wellplate) Mode

When acquiring from wellplate positions (region names match pattern `[A-Z]+\d+`):

```
{experiment}/
└── plate.ome.zarr/
    ├── zarr.json          # Plate metadata (ome.plate)
    ├── A/
    │   ├── zarr.json      # Row group (no metadata; Zarr v3 has no implicit groups)
    │   └── 1/
    │       ├── zarr.json  # Well metadata (ome.well)
    │       ├── 0/
    │       │   ├── zarr.json  # FOV group (ome.multiscales, omero)
    │       │   └── 0/         # 5D array (T, C, Z, Y, X)
    │       └── 1/
    │           └── ...
    └── B/
        └── ...
```

### Per-FOV Mode (Default)

For non-wellplate acquisitions:

```
{experiment}/
└── zarr/
    └── {region}/
        ├── fov_0.ome.zarr/
        │   ├── zarr.json      # OME metadata
        │   └── 0/             # 5D array (T, C, Z, Y, X)
        └── fov_1.ome.zarr/
            └── ...
```

### 6D Mode (ZARR_USE_6D_FOV_DIMENSION=True)

Combines all FOVs into a single zarr store per region. **Warning:** This is a non-standard OME-NGFF layout with a 6D (FOV, T, C, Z, Y, X) array structure. Most standard OME-NGFF viewers (napari-ome-zarr, OMERO, etc.) expect 5D arrays and may not read this format correctly. Use only with Squid or tools that explicitly support 6D arrays:

```
{experiment}/
└── zarr/
    └── {region}/
        └── acquisition.zarr/     # 6D array at root (FOV, T, C, Z, Y, X)
            └── zarr.json         # OME metadata (datasets.path = ".")
```

Note: Unlike HCS/per-FOV modes where the array is in a `/0` subdirectory, 6D mode stores the array at the zarr root with `datasets.path = "."` in the metadata.

## Array Structure

### 5D Arrays (Standard)

Shape: `(T, C, Z, Y, X)` where:
- T = number of timepoints
- C = number of channels
- Z = number of z-levels
- Y, X = image dimensions

### 6D Arrays (Non-standard)

Shape: `(FOV, T, C, Z, Y, X)` where:
- FOV = number of fields of view in the region
- Other dimensions same as 5D

## Metadata Structure (OME-NGFF 0.5)

```json
{
  "ome": {
    "version": "0.5",
    "multiscales": [{
      "version": "0.5",
      "axes": [
        {"name": "t", "type": "time", "unit": "second"},
        {"name": "c", "type": "channel"},
        {"name": "z", "type": "space", "unit": "micrometer"},
        {"name": "y", "type": "space", "unit": "micrometer"},
        {"name": "x", "type": "space", "unit": "micrometer"}
      ],
      "datasets": [{"path": "0", "coordinateTransformations": [...]}]  // "." for 6D mode
    }],
    "omero": {
      "version": "0.5",
      "channels": [
        {"label": "DAPI", "color": "0000FF", "window": {"start": 0, "end": 65535}},
        {"label": "GFP", "color": "00FF00", "window": {"start": 0, "end": 65535}}
      ]
    }
  },
  "_squid": {
    "structure": "5D-TCZYX",
    "pixel_size_um": 0.5,
    "pixel_size_source": "calibrated",
    "image_to_stage": {
      "matrix_um_per_px": [[0.49995, -0.00707], [0.00707, 0.49995]],
      "camera_rotation_deg": 0.81,
      "xy_offset_um": [10.4, 66.8],
      "reference_objective": "4x",
      "xy_offset_reason": ""
    },
    "compression": "fast",
    "acquisition_complete": true
  }
}
```

`acquisition_complete` is written when the acquisition ends. It is `true` only when every planned plane of that
array was written: every time point, channel and z (and every FOV in 6D mode). It is `false` while the
acquisition runs, and stays `false` after an abort, a failed save or a skipped time point.

`image_to_stage` says how the image lies on the stage, measured in **Utils > Objective Calibration**. It is `null`
without a valid calibration. The same record is in `acquisition parameters.json`, and in `acquisition.yaml` under
`objective`. A pixel `p` = (column, row) from the image centre, in an image taken at stage position `S` (µm), is at

```
S + matrix_um_per_px · p - xy_offset_um
```

The matrix holds the pixel size and the camera's rotation (`camera_rotation_deg` repeats the angle for reading).
`xy_offset_um` is the objective's offset from `reference_objective`: with it, images of different objectives share
one set of stage coordinates. When the offset is unknown it is `null`, never zero, and `xy_offset_reason` says why;
positions are then right within that objective only. In Python, `squid.objective_calibration.placement.ImagePlacement`
reads the record and gives the affine of each image. Squid does not rotate or shift the saved pixels.

Each array's own `zarr.json` carries `dimension_names` matching the axes
(`["t", "c", "z", "y", "x"]`, or `["fov", "t", "c", "z", "y", "x"]` in 6D mode), as OME-NGFF 0.5 requires.

CI writes a small HCS plate and a per-FOV image and opens them with
[ngff-zarr](https://github.com/thewtex/ngff-zarr) (with validation) and
[iohub](https://github.com/czbiohub-sf/iohub); see `tests/ngff_readers/`.

## Sharding and Chunks

Zarr v3 uses sharding to optimize both read and write performance:

- **Shard size**: One full frame (all z-levels for one timepoint/channel/FOV)
- **Chunk size**: Configurable via `ZARR_CHUNK_MODE`:
  - `full_frame`: Each chunk is a full image plane (simplest)
  - `tiled_512`: 512x512 pixel chunks for tiled visualization
  - `tiled_256`: 256x256 pixel chunks for fine-grained streaming

## Configuration Options

| Setting | Values | Description |
|---------|--------|-------------|
| `FILE_SAVING_OPTION` | ZARR_V3 | Enable Zarr v3 format (shown as "OME-Zarr 0.5" in Preferences) |
| `ZARR_COMPRESSION` | none, fast, balanced, best | Compression level |
| `ZARR_CHUNK_MODE` | full_frame, tiled_512, tiled_256 | Chunk size |
| `ZARR_USE_6D_FOV_DIMENSION` | True/False | 6D array with FOV dimension |

## Live Viewing

When acquiring with Zarr v3 format, the NDViewer automatically uses the zarr push API for live viewing. This requires:

1. ndviewer_light with zarr support
2. The zarr stores to be accessible from the main process

See [NDViewer Tab](ndviewer-tab.md) for details on live viewing.

### Limitations

- **Multi-region 6D mode**: Only the first region is viewable during live acquisition. Reload the dataset after acquisition to view all regions.
- **Zarr support required**: If ndviewer_light doesn't have zarr support, a placeholder message will be shown instead of the live view.

## Opening Zarr Files

### TensorStore (Recommended)

TensorStore is the recommended library for reading Zarr v3 files. It works with any Python version.

```python
import tensorstore as ts

# Open HCS plate array
spec = {
    "driver": "zarr3",
    "kvstore": {"driver": "file", "path": "path/to/plate.ome.zarr/A/1/0/0"},
}
store = ts.open(spec, read=True).result()
print(f"Shape: {store.shape}")  # (T, C, Z, Y, X)
data = store[0, 0, 0, :, :].read().result()  # Read first frame
```

### zarr-python v3

Requires `zarr>=3.0` and **Python >=3.11**.

```python
import zarr

store = zarr.open_group("path/to/plate.ome.zarr/A/1/0", mode='r')
data = store["0"][0, 0, 0, :, :]  # Read first frame
```

### napari

> **Note:** napari-ome-zarr does not yet support Zarr v3 format ([ome/napari-ome-zarr#139](https://github.com/ome/napari-ome-zarr/issues/139)). Use TensorStore to read Zarr v3 files until napari adds support.

## Related Documentation

- [NDViewer Tab](ndviewer-tab.md) - Live viewing during acquisition
