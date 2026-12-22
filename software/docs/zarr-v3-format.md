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
    │       │   ├── 0/               # 5D array (T, C, Z, Y, X)
    │       │   ├── preview_middle/  # the middle z plane of every T and C, 8 times smaller (see "Previews")
    │       │   └── preview_mip/     # the max over z of every T and C, 8 times smaller (z-stacks only)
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

### Previews

In HCS and per-FOV mode two small arrays are written next to `0`, for a program that shows many FOVs at once
(the plate viewer's plate) to read in place of the full planes. Each holds one picture per time point and
channel, 8 times smaller than a plane (blocks of 8 x 8 pixels averaged, same data type), shape
`(T, C, 1, Y // 8, X // 8)`:

- `preview_middle`: the middle z plane (z index `Z // 2`).
- `preview_mip`: the max over z, taken over the planes' 8 x 8 averages. Not written when there is one z plane
  (it would be the middle plane again).

A 2084 x 2084 plane gives a 260 x 260 picture. The cost is a few ms per plane in the saving process (the
averaging) and two small files per z-stack.

- They are not levels of the image (they do not hold every z): `multiscales` lists `0` only, so napari and
  other readers of the image are not affected. The FOV group's `_squid.previews` says where they are:
  `{"step": 8, "middle_plane": "preview_middle", "middle_z": 2, "max_projection": "preview_mip"}`.
- A picture is one file, whatever the chunk mode and compression of the images, and it is written before the
  plane that completes it: a reader that finds the middle plane's file finds the middle preview, and one that
  finds every plane of a stack finds its max projection. The planes of a stack can come in any order.
- A stack that is not finished (an aborted run) has no max projection.
- A preview that cannot be written is logged once and no more are written for that FOV; the images are saved
  all the same. A reader must fall back on the planes.
- None in 6D mode, for images that are not 8-bit or 16-bit, or with a side under 8 pixels.
- What they cost a run, in the save process: the 8 x 8 averages of every plane (about 4 ms for a 2084 x 2084
  frame, 17 ms for 5472 x 3648) and one small file per preview. A preview file is written without waiting for
  the disk to confirm it (the images do wait): for one lost in a power cut a reader falls back on the planes.
  The plate viewer then shows that stack by its middle plane, also where the max projection was asked for.
- To turn them off: `zarr_previews = False` under `[GENERAL]` in the configuration `.ini`. The output is then
  `0` only.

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
    "compression": "fast",
    "acquisition_complete": true
  }
}
```

`acquisition_complete` is written when the acquisition ends. It is `true` only when every planned plane of that
array was written: every time point, channel and z (and every FOV in 6D mode). It is `false` while the
acquisition runs, and stays `false` after an abort, a failed save or a skipped time point.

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
| `ZARR_PREVIEWS` | True/False | The middle plane and the max projection of every z-stack, 8 times smaller (default True) |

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
