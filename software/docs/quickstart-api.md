# Quickstart: Run a Plate Scan via the API

Run an automated well-plate scan without touching the GUI. This is the 5-minute
version; for the full endpoint reference see [core-service-api.md](core-service-api.md).

## 1. Start the software

```bash
cd software
python3 main_hcs.py --simulation --start-server   # drop --simulation on a real instrument
```

No screen attached, or driving the instrument from a scheduler? Run the same API
without the GUI:

```bash
python3 main_headless.py --simulation             # Ctrl+C or SIGTERM to stop
```

Headless mode serves the identical API; on shutdown an in-flight acquisition is
aborted safely first. There is no live view — images go to disk and progress
comes from `/v1/jobs`.

Wait ~30 s, then confirm the API is up:

```bash
curl http://127.0.0.1:8060/v1/healthz          # -> {"alive": true}
```

Open **http://127.0.0.1:8060/docs** in a browser to explore and try every endpoint interactively.

> **macOS note:** if requests hang after the window is hidden, launch with
> `caffeinate -i python3 main_hcs.py ...` (macOS "App Nap" pauses background processes).

## 2. See what's available

```bash
curl http://127.0.0.1:8060/v1/imaging/channels      # channel names for the current objective
curl http://127.0.0.1:8060/v1/sample_formats        # supported plate formats
curl http://127.0.0.1:8060/v1/system/capabilities   # objectives, stage limits, camera, versions
```

Channel names must match exactly, e.g. `BF LED matrix full`, `Fluorescence 488 nm Ex`.

## 3. Reserve the microscope

With Squid's window open, the window has the microscope until you take it for the API:

```bash
curl -X POST http://127.0.0.1:8060/v1/system/reserve     # -> {"state": "RESERVED", "no_op": false}
```

From now on runs are started over the API, and the window's own Start and Snap Images are refused; it shows
"Reserved over the API" with a **Take back** button. When you are done:

```bash
curl -X POST http://127.0.0.1:8060/v1/system/release     # not during a run
```

Without this step a start is answered 409, `Refused: Squid's window has the microscope. Reserve it first ...`.
Headless (`main_headless.py`) there is no window and the step is not needed; it does no harm there.

## 4. Run a scan — pick one of three ways

### A. Inline grid (fastest — no setup)

Name wells, channels, and an FOV grid per well. Single z-plane, single timepoint.

```bash
curl -X POST http://127.0.0.1:8060/v1/acquisitions \
  -H 'Content-Type: application/json' \
  -d '{
    "experiment_id": "my_scan",
    "grid": {
      "wells": "A1:B3",
      "channels": ["BF LED matrix full", "Fluorescence 488 nm Ex"],
      "nx": 2, "ny": 2,
      "overlap_percent": 10,
      "wellplate_format": "96 well plate"
    },
    "overrides": {"output_path": "/tmp/scans"}
  }'
```

`wells` accepts a range (`A1:B3`) or a list (`A1,A2,B1`). Add autofocus with
`"autofocus": {"reflection": true}`.

### B. Named method (reusable — best for schedulers)

Store a full acquisition definition once (z-stack, timelapse, AF, regions), then run it by name.
No filesystem access needed — author it entirely over the API.

```bash
# Create the method (one time)
curl -X POST http://127.0.0.1:8060/v1/methods \
  -H 'Content-Type: application/json' \
  -d '{
    "name": "spheroid_4ch_20x",
    "config": {
      "acquisition": {"widget_type": "wellplate"},
      "sample": {"wellplate_format": "96 well plate"},
      "z_stack": {"nz": 5, "delta_z_mm": 0.002},
      "time_series": {"nt": 1, "delta_t_s": 0},
      "channels": [{"name": "BF LED matrix full"}, {"name": "Fluorescence 488 nm Ex"}],
      "autofocus": {"contrast_af": false, "laser_af": true},
      "wellplate_scan": {
        "overlap_percent": 10,
        "wells": "A1:B3",
        "fov_pattern": {"type": "centered_grid", "nx": 3, "ny": 3},
        "well_z_offsets_um": {"A1": 0, "default": -5},
        "z_plan": {"type": "focus_map", "generate": true}
      }
    }
  }'

# Run it, overriding wells and output path per run
curl -X POST http://127.0.0.1:8060/v1/acquisitions \
  -H "Content-Type: application/json" \
  -d '{"method": "spheroid_4ch_20x",
       "overrides": {"wells": "A1:D6", "output_path": "/data/exp42"}}'
```

The three schema-v2 fields above are optional (all `wellplate_scan`):
- `fov_pattern` sets the per-well FOV layout — here a 3×3 grid centered on each well (types: `coverage`, `centered_grid`, `grid_subset`, `random`; all but `coverage` require `wells`).
- `well_z_offsets_um` shifts the laser-AF focus target per well in µm from the AF reference plane (needs `laser_af: true`; a `default` key covers unlisted wells).
- `z_plan` positions the stage in Z before AF for tilted plates — `generate: true` measures a focus map at run start, or give three `points` (`[x_mm, y_mm, z_mm]`) defining a plane.

See the [Method schema v2](core-service-api.md#method-schema-v2) reference for the full field spec.

Name wells with `wellplate_scan.wells` (`"A1:B3"` range or `"A1,A2,B1"` list) — X/Y are
derived from the plate definition, so no coordinates are stored in the method. **Z is not
stored in a wells-by-name method**: by default the run baselines on the current stage
position at start. Pass `"z_reference": {"z_mm": 2.1}` on the acquisition request for an
explicit baseline, or `"z_reference": "autofocus"` to require a stored/ready autofocus for
the run. For irregular or manually-placed regions, `wellplate_scan.regions` with per-region
`center_mm` (including Z) is still supported — but a method uses either `wells` **or**
`regions`, not both.

`curl http://127.0.0.1:8060/v1/methods` lists methods; `GET /v1/methods/{name}` shows one.
A `wells` override replaces the stored wells/regions. You can also author a method by saving
an acquisition in the GUI and copying its YAML into `machine_configs/acquisition_methods/`.

### C. Existing GUI-saved YAML

Point at any `acquisition.yaml` a previous GUI session saved:

```bash
curl -X POST http://127.0.0.1:8060/v1/acquisitions \
  -H "Content-Type: application/json" \
  -d '{"yaml_path": "/path/to/acquisition.yaml", "overrides": {"wells": "A1:B2"}}'
```

## 5. What you get back

Every start returns **202 Accepted** with a job handle:

```json
{
  "job_id": "5903a3e01d4f",
  "expected_fov_count": 1,
  "expected_image_count": 1,
  "output_dir": "/tmp/scans/my_scan_2026-07-03_17-23-56"
}
```

## 6. Track it

```bash
curl http://127.0.0.1:8060/v1/jobs/5903a3e01d4f
```

```json
{
  "state": "COMPLETED",
  "outcome": "SUCCESS",
  "progress": {"images_acquired": 1, "total_images": 1,
               "af_failures": 0, "save_failures": 0, "elapsed_s": 1.6},
  "result": {"output_dir": "...", "image_count_written": 1,
             "end_reason": "completed", "skipped_fovs": []}
}
```

- `state`: `ACCEPTED` → `RUNNING` → `COMPLETED`. `outcome`: `SUCCESS` / `FAILURE` / `ABORTED` / `PARTIAL`.
- A `.done` file appears in `output_dir` when data is fully written to disk.
- `curl http://127.0.0.1:8060/v1/jobs/last` returns the most recent job (survives restarts).

Live event stream instead of polling:

```bash
curl -N http://127.0.0.1:8060/v1/events    # state_changed, progress, job_completed, fault
```

Abort a running scan:

```bash
curl -X POST http://127.0.0.1:8060/v1/jobs/5903a3e01d4f/abort   # graceful; finishes current FOV
```

## 7. Validate before running (optional)

`preflight` runs all checks of the request (channels, format, wells, disk space) with **no hardware motion**; it
does not look at the reservation of step 3:

```bash
curl -X POST http://127.0.0.1:8060/v1/acquisitions/preflight -H "Content-Type: application/json" -d '<same body as the run>'
# -> {"ok": true, "checks": [{"name": "channels", "ok": true}, ...]}
```

## Prefer a command line or an AI assistant?

Same three modes, wrapped:

```bash
# CLI script
python scripts/run_acquisition.py --method spheroid_4ch_20x --wells "A1:B3" --wait
python scripts/run_acquisition.py --yaml acquisition.yaml --wait

# (the script reserves the microscope before its start; with --wait it gives it back after the run)

# Claude Code (MCP): just ask in plain language, e.g.
#   "scan wells A1 to B3 in brightfield and 488, then tell me when it's done"
```

For the plain-English/Claude route, see the [Control-with-Claude Quickstart](quickstart-mcp.md).

## If something fails

Every error is a structured fault you can branch on — never a bare string:

```json
{"error": {"category": "CONFIG", "code": 3001, "recoverable": false,
           "scheduler_action": "REJECT_PLATE", "terminal": true,
           "message": "Channel 'GFP' not found for objective '20x'"}}
```

Common ones: `CONFIG` (unknown channel/objective/format), `INVALID_PARAM` (out of range),
`IO` (output path not writable / disk full), `HARDWARE_TRANSIENT` (retryable). Full catalogue
in [core-service-api.md](core-service-api.md#fault-model).
