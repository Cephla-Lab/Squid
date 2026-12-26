# Core Service API

The Squid GUI process embeds a REST + Server-Sent-Events API (`squid_service`) for programmatic control:
starting/monitoring acquisitions, moving the stage, selecting channels, running autofocus, and more. This
is the API used by [`scripts/run_acquisition.py`](../scripts/run_acquisition.py) and the
[MCP bridge](mcp_integration.md); it can also be driven directly with `curl`/`httpx`/any HTTP client.

> **New here? Start with the [API Quickstart](quickstart-api.md)** — the 5-minute,
> copy-paste version. This document is the complete reference.

## Overview

- **Base URL:** `http://127.0.0.1:8060` by default (see [Configuration](#configuration) to change host/port)
- **Interactive docs:** `GET /docs` (Swagger UI) and `GET /openapi.json` are always available, unauthenticated-or-not per the auth setting
- **Transport:** HTTP/1.1 + JSON only — there is no TLS termination built in; put a reverse proxy in front if you need it on a non-loopback network
- **Versioning:** all routes are prefixed `/v1/...`, `GET /v1/healthz` (always open) included
- **Two ways to serve it:** inside the GUI process (`main_hcs.py --start-server`, or the Settings toggle) or
  GUI-free via `python3 main_headless.py [--simulation]` — same API, same configuration. Headless mode stops on
  SIGINT/SIGTERM, aborting any in-flight acquisition before closing the hardware; there is no live view.

### Deviations from the (aspirational) spec

This implementation intentionally deviates from the abstract Core Service spec in a few places:

1. **Acquisition source is `yaml_path`, `method`, or `grid` (exactly one), not just a method name.** The spec
   envisions purely named methods; this implementation additionally accepts a filesystem path to an
   `acquisition.yaml` (as saved by the GUI) or an inline grid-scan spec, for backward compatibility with the
   existing GUI-driven workflow. See [Starting an acquisition](#starting-an-acquisition).
2. **Auth is off by default on loopback binds.** The spec assumes auth-on-by-default; here, a server bound to
   `127.0.0.1`/`localhost` may run without a bearer token (matching the previous TCP server's trust model).
   Binding to any non-loopback host makes `auth_enabled=true` + a non-empty `auth_token` **mandatory** — the
   server refuses to start otherwise. See [Authentication](#authentication).
3. **HTTP only, no built-in TLS.**
4. **Several endpoints intentionally return `501 Not Implemented`** rather than being unimplemented-by-omission,
   so the route shape and the compliance gap are both visible in the OpenAPI schema. See
   [Deferred endpoints](#deferred-endpoints-501).

## Endpoint reference

Every non-2xx response body is `{"error": <Fault>}` — see [Fault model](#fault-model). An address that does not exist (404) and a method an address does not take (405, `PROTOCOL_UNKNOWN_RESOURCE`) are answered in the same form.
Three answers come from the web server or its framework and are not in that shape: the redirect (`307`) from
an address written with a slash at its end to the address without it, `400 {"detail": ...}` for a body that
cannot be read as text, and a plain-text `400` for a request that is not valid HTTP.

### Meta

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/v1/healthz` | open | Liveness check: `{"alive": true}` |
| GET | `/v1/sample_formats` | | List every known wellplate/sample format and its layout (URS API-LAB-001) |

### System

| Method | Path | Body | Description |
|--------|------|------|-------------|
| POST | `/v1/system/initialize` | `{"home": bool, "objective_lowered": bool}` (optional) | Initialize the instrument, optionally homing all axes |
| POST | `/v1/system/reset` | | Reset from an error/recovering state |
| GET | `/v1/system/status` | | Instrument state, active job id, latest fault, last-acquisition summary |
| GET | `/v1/system/heartbeat` | | `{"alive", "monotonic_ns", "state"}` — cheap, in-process, no MCU round-trip |
| GET | `/v1/system/capabilities` | | Channels, objectives, stage travel ranges, camera info, simulation flag |
| GET | `/v1/system/version` | | Software/API/firmware version strings |
| GET | `/v1/system/auth_status` | open | `{"auth_enabled", "bind_to_tls", "scheme"}` |
| GET | `/v1/system/faults?since=&limit=` | | Fault history (monotonic `sequence` cursor) |
| POST | `/v1/system/reserve` | | Take the microscope for runs started over the API: see [One starter of runs at a time](#one-starter-of-runs-at-a-time). `{"state": "RESERVED", "no_op": false}` |
| POST | `/v1/system/release` | | Give it back. `{"state": "INITIALIZED", "no_op": false}` |
| POST | `/v1/system/shutdown` | | **501** — see [Deferred endpoints](#deferred-endpoints-501) |

### Motion

| Method | Path | Body | Description |
|--------|------|------|-------------|
| GET | `/v1/motion/position` | | Current XYZ stage position (mm) |
| POST | `/v1/motion/move` | `MoveRequest{mode: absolute\|relative, x, y, z, block_until_complete}` | Move the stage |
| POST | `/v1/motion/home` | `{"objective_lowered": bool}` (optional) | Home all axes |

### Imaging

| Method | Path | Body | Description |
|--------|------|------|-------------|
| GET | `/v1/imaging/channels` | | Channels available for the current objective |
| POST | `/v1/imaging/channel` | `{"name": str}` | Select the active channel |
| POST | `/v1/imaging/exposure` | `{"exposure_ms": float, "channel": str?}` | Set exposure time |
| POST | `/v1/imaging/intensity` | `{"channel": str, "intensity": float}` | Set illumination intensity (0-100%) |
| POST | `/v1/imaging/illumination/on` \| `/off` | | Toggle illumination |
| GET | `/v1/imaging/objectives` | | List objectives + current selection |
| GET \| POST | `/v1/imaging/objective` | `{"name": str}` (POST) | Get/set the current objective |
| POST | `/v1/imaging/acquire` | `{"channel": str?, "save_path": str?}` | Capture a single image |
| POST | `/v1/imaging/live/start` \| `/stop` | | Toggle live camera streaming |

### Autofocus

| Method | Path | Body | Description |
|--------|------|------|-------------|
| POST | `/v1/autofocus/run` | `{"mode": "reflection", "target_um": float}` | Run reflection (laser) autofocus |
| GET | `/v1/autofocus/status` | | Hardware/reference readiness |
| POST | `/v1/autofocus/store_reference` | | Capture the current laser spot as the new reference |
| POST | `/v1/autofocus/correct` | `{"threshold_um": float}` | Apply a correction if drift exceeds the threshold |
| POST | `/v1/autofocus/acquire_image` | `{"save_path": str?, "use_last_frame": bool}` | Grab a laser-AF camera frame |

### Acquisitions & Jobs

| Method | Path | Body | Description |
|--------|------|------|-------------|
| POST | `/v1/acquisitions/preflight` | `AcquisitionRequest` | Run validation checks without starting anything |
| POST | `/v1/acquisitions` | `AcquisitionRequest` | Start an acquisition. **202** + `Location: /v1/jobs/{id}` on acceptance |
| GET | `/v1/jobs/last` | | Most recent job |
| GET | `/v1/jobs/{job_id}` | | Job record: state, progress, result, outcome |
| POST | `/v1/jobs/{job_id}/abort` | `{"timeout_s": float}` (optional) | Gracefully abort a running job |
| POST | `/v1/jobs/{job_id}/emergency_stop` | | **501** |

`AcquisitionRequest` requires **exactly one** of `method`, `yaml_path`, `grid`, plus optional
`experiment_id`, `operator`, `scheduler_job_id`, `autofocus` overrides, and `overrides`
(`wells`, `output_path`, `sample_format`). See [Starting an acquisition](#starting-an-acquisition).

### Methods

Named, server-side acquisition configurations (URS API-METH-001..005) — see [Method registry](#method-registry) below.

| Method | Path | Body | Description |
|--------|------|------|-------------|
| GET | `/v1/methods` | | List all methods with a summary (channels, objective, nz/nt, ...) |
| GET | `/v1/methods/{name}` | | Full method config |
| POST | `/v1/methods` | `{"name": str, "config": dict}` | Create a method. **201** |
| PUT | `/v1/methods/{name}` | `{"config": dict}` | Update (overwrite) a method |
| DELETE | `/v1/methods/{name}` | | Delete a method (rejected while an acquisition is running) |
| POST | `/v1/methods/{name}/validate` | | Run preflight-style checks against a stored method |

### Debug

| Method | Path | Body | Description |
|--------|------|------|-------------|
| POST | `/v1/debug/python_exec` | `{"code": str}` | Execute Python with microscope objects in scope. **403** when disabled |
| GET | `/v1/debug/python_exec/status` | | `{"enabled": bool}` |
| GET | `/v1/debug/settings` | | `{"performance_mode", "save_downsampled_well_images", "display_mosaic_view"}` |
| POST | `/v1/debug/settings` | any subset of the above, all optional | Update one or more debug settings |

`python_exec` is **not sandboxed**. It is gated by the GUI opt-in toggle (**Settings → Enable MCP Python
Exec**) and is intended only for loopback binds — do not expose it on a non-loopback network.

`GET /v1/debug/settings` has no `display_plate_view` field: the legacy `DISPLAY_PLATE_VIEW` flag it used to
report no longer exists (plate view was unified into the mosaic view / `UnifiedMosaicWidget`, governed
solely by `display_mosaic_view`). `performance_mode` is `null` when no GUI is attached (headless service).

### Events

| Method | Path | Description |
|--------|------|-------------|
| GET | `/v1/events` | Server-Sent-Events stream — see [SSE](#server-sent-events) |

## Fault model

Every non-2xx response body has the shape `{"error": Fault}`:

```json
{
  "error": {
    "category": "INVALID_PARAM",
    "code": 2001,
    "recoverable": false,
    "scheduler_action": "REJECT_PLATE",
    "sequence": 42,
    "component": "stage.x",
    "message": "x target 200.000 mm outside [0.0, 120.0]",
    "detail": {"axis": "x", "target_mm": 200.0},
    "timestamp": "2026-07-02T12:00:00Z",
    "terminal": false,
    "operator_intervention_required": false,
    "plate_removable": true,
    "resolved_at": null,
    "resolved_by": null
  }
}
```

Drivers should branch on `category`/`code`/`terminal`, not on the HTTP status code or message text (the
HTTP status is advisory triage only). Codes are allocated in 1000-blocks per category:

| Category | Code block | Meaning | Typical HTTP status |
|----------|-----------|---------|---------------------|
| `PROTOCOL` | 1xxx | Unknown resource, wrong state, schema violation, auth, forbidden, not-implemented, an `Idempotency-Key` used for another request (1007) or whose first request is still being answered (1008), a request over a limit (1009, 1010, 1011: see [Limits](#limits)) | 401/403/404/408/409/413/422/501/503 |
| `INVALID_PARAM` | 2xxx | Out-of-range or malformed request parameter | 400 |
| `CONFIG` | 3xxx | Unknown channel/objective, missing capability, hardware mismatch | 422 |
| `HARDWARE_TRANSIENT` | 4xxx | Timeout or other retryable hardware issue | 503 |
| `HARDWARE_FAULT` | 5xxx | Hardware fault (5999 = internal error) | 500/503 |
| `ACQUISITION` | 6xxx | Failed to start, or runtime failure during a run | 503 |
| `IO` | 7xxx | Path not writable, disk full, other I/O error | 500/507 |
| `AUTOFOCUS` | 8xxx | Autofocus failure or not-ready | 503 |

`scheduler_action` is one of `RETRY`, `ABORT_PLATE`, `REJECT_PLATE`, `PAUSE_INSTRUMENT`, `ESCALATE_OPERATOR`
— a hint for an automated scheduler about how to react; it does not change what the API call itself did.

`GET /v1/system/faults?since=&limit=` returns the fault history (monotonically increasing `sequence`); poll
it with `since=<last sequence you've seen>` to get only new faults.

## Instrument state

`GET /v1/system/status` reports `state`, one of (`squid_service/state.py`):

| State | Meaning |
|-------|---------|
| `UNINITIALIZED` | Service constructed but `initialize()` not yet called |
| `INITIALIZING` | Homing/initialization in progress |
| `INITIALIZED` | Idle and ready to accept commands |
| `RESERVED` | As `INITIALIZED`, with the microscope reserved over the API: see [One starter of runs at a time](#one-starter-of-runs-at-a-time) |
| `ACQUIRING` | An acquisition job is actively imaging |
| `PROCESSING` | Acquisition imaging finished; post-processing/writers draining |
| `ERROR` | An unrecoverable fault occurred; call `POST /v1/system/reset` after resolving it |
| `RECOVERING` | Recovering from an error |
| `SHUTTING_DOWN` | The program is ending (headless: Ctrl+C or SIGTERM). A run in progress was stopped first; every command that changes something is refused with `PROTOCOL_WRONG_STATE` (1002), `Refused: the service is shutting down` |

### One starter of runs at a time

Runs are started in one place at a time: in Squid's window, or over this API.

- **With Squid's window** (`main_hcs.py`) the window has the microscope when the program starts, and
  `POST /v1/acquisitions` answers 409 with a `PROTOCOL_WRONG_STATE` (1002) fault that says to reserve first.
  Nothing was read or changed: the window's regions and settings are as they were.
- `POST /v1/system/reserve` takes the microscope for the API. The state reads `RESERVED`. From then on runs are
  started over the API, and every start from the window's side is refused: the Start and Snap Images buttons of
  its tabs, the legacy TCP control server's `run_acquisition` commands, a workflow and a fluidics protocol (neither
  is started while reserved). The window shows a bar, "Reserved over the API: runs are started there.", with a
  **Take back** button. Moving the stage, live view and every other control of the window work as before.
- `POST /v1/system/release` gives it back. So does **Take back** in the window: a client that listens to
  `/v1/events` sees `state_changed` from `RESERVED` to `INITIALIZED`, and its next start is refused until it
  reserves again.
- A reservation does not end with a run (the state reads `RESERVED` again after it, so a scheduler runs plate
  after plate), nor with an error (`reset` and `initialize` end in `RESERVED`), nor after any time, nor when the
  servers are switched off in the window's Settings menu. It ends with `release`, with **Take back**, or with the
  program.
- Neither `release` nor **Take back** is accepted during a run (409, and the window says why): stop the run
  first with `POST /v1/jobs/{job_id}/abort`. A run from a file or a method also shows in its tab of the window,
  whose button stops it; a `grid` run has no Stop in the window.
- `reserve` is refused (409, the message says which) while the window's side has a run of its own: one that is
  in progress or starting, one that is being prepared (a Start whose question is still open, a control-server
  command that is building its regions), and for the whole of a workflow or a fluidics protocol, also between two
  of its runs and while it is paused. It is refused in every state but `INITIALIZED` too. `reserve` on a reserved
  microscope and `release` on one that is not answer 200 with `"no_op": true`.
- **Without a window** (`main_headless.py`) nobody else can start a run: `POST /v1/acquisitions` needs no
  reservation. `reserve` and `release` work the same, so a client that always reserves first runs unchanged
  against both programs.

Every other command (moves, single images, live, autofocus, channel settings) is accepted with or without a
reservation, as before. `POST /v1/system/initialize` keeps the window from starting a run from its first probe to
its end, and is refused where `reserve` is: while the window's side has a run of its own, a workflow or a fluidics
protocol. `POST /v1/acquisitions/preflight` checks the request, not who has the microscope: it can pass on a
microscope that is not reserved yet.

### One thing drives the stage at a time

The stage has one owner at a time, shared with the GUI and the legacy TCP control server: an acquisition, a
homing, a move from another client, the loading position, an objective swap. While something else holds the
stage, `POST /v1/motion/move`, `POST /v1/motion/home`, `POST /v1/system/initialize` with `"home": true`,
`POST /v1/autofocus/run`, `POST /v1/autofocus/correct`, `POST /v1/imaging/objective` (on a system with an
objective changer) and `POST /v1/acquisitions` answer 409 with a `PROTOCOL_WRONG_STATE` (1002) fault whose
message says what holds it (`Refused: an acquisition is running`, `Home XYZ refused: ...`); nothing has moved.
While the stage is homing, `POST /v1/imaging/objective` is refused in the same way on every system.
The instrument `state` is not changed by such a refusal: it stays `INITIALIZED` (or `RESERVED`). A move that fails part-way
(a timeout) keeps the stage until the controller reports it stopped; moves are refused until then.

On a piezo-only system (no Z stepper) the software cannot move the objective clear, so a home of X and Y needs
the caller's word that it was lowered by hand: `"objective_lowered": true` in the body of `POST /v1/motion/home`,
or of `initialize` together with `"home": true`. Without it both answer with a `CONFIG_CAPABILITY_MISSING` fault
there, and nothing moves. Other systems ignore the field.

## Jobs lifecycle

Acquisitions are asynchronous jobs:

```bash
# 1. Start (accepts a job, returns immediately)
curl -i -X POST http://127.0.0.1:8060/v1/acquisitions \
  -H "Content-Type: application/json" \
  -d '{"yaml_path": "/path/to/acquisition.yaml", "overrides": {"output_path": "/data/out"}}'
# HTTP/1.1 202 Accepted
# Location: /v1/jobs/c46b7c7d825b
# {"job_id": "c46b7c7d825b", "kind": "acquisition", "experiment_id": "...",
#  "expected_fov_count": 1, "expected_image_count": 6, "output_dir": "/data/out/...",
#  "accepted_at": "2026-07-02T12:00:00Z"}

# 2. Poll until COMPLETED (see Polling guidance below)
curl http://127.0.0.1:8060/v1/jobs/c46b7c7d825b
# {"job_id": "...", "state": "RUNNING", "progress": {"images_acquired": 2, "total_images": 6, ...}, ...}
# ... poll again ...
# {"job_id": "...", "state": "COMPLETED", "outcome": "SUCCESS",
#  "result": {"end_reason": "completed", "output_dir": "...", "image_count_written": 6, ...}}
```

Job `state` is one of `ACCEPTED`, `RUNNING`, `COMPLETED`. Once `COMPLETED`, `outcome` is one of `SUCCESS`,
`FAILURE`, `ABORTED`, `PARTIAL`. Only one acquisition may run at a time; starting a second while one is
active fails with a `PROTOCOL_WRONG_STATE` (1002) fault.

A start that passes the checks above and is then turned down by the acquisition controller (its own validation,
or the stage taken by something else in that instant) is still answered 202: the job goes straight to
`COMPLETED` with `outcome` `FAILURE` and an `ACQUISITION_START_FAILED` (6001) fault, whose message is
`Refused: <what holds the stage>` when the start was refused. The instrument is `INITIALIZED` again.

`result.image_count_written` is the number of images saved: `0` for a run that was told to save nothing
(`skip_saving` in its YAML), however many it took (`progress.images_acquired`). `progress.af_failures` counts the
laser autofocus failures of every time point of the run.

Once a job reads `COMPLETED`, the next acquisition may be started at once. The run that just ended may still be
closing its own log for a moment: the new start waits for that (up to 30 s) and then goes ahead.

### Starting an acquisition

`AcquisitionRequest` requires exactly one of:

- `yaml_path` — absolute path to a GUI-saved `acquisition.yaml` (wellplate mode only). Every acquisition setting
  comes from the file, as when the legacy TCP control server runs it: a region's saved FOV positions (`fovs`,
  or the `coordinates.csv` next to a file that has none) are imaged at their saved X and Y, and a region without
  them is laid out again from its centre, scan size and overlap. Z never comes from the file: see `z_reference`.
- `method` — name of a method registered under [Method registry](#method-registry)
- `grid` — inline grid-scan spec: `{"wells": "A1:B3", "channels": [...], "nx", "ny", "overlap_percent", "wellplate_format"}`.
  A single plane with no autofocus, of wells picked by name. Its images are always saved: nothing the request
  does not name is kept from the run before (a "skip saving" from a YAML run or from the GUI's box, for one).
  `overlap_percent` is -1000 to 99 (a negative value leaves a gap between the fields of view). A grid names its
  own wells and plate: `overrides.wells` and `overrides.sample_format` are refused with it (422).

A range of wells (`"A1:H12"`) may name at most 1536 wells, the largest plate.

Optional fields: `experiment_id`, `operator`, `scheduler_job_id` (audit trail, written to
`<output_dir>/api_request.json`), `autofocus: {"reflection": bool?, "contrast": bool?}` (override the
YAML/method's autofocus flags), `overrides: {"wells", "output_path", "sample_format"}`, and
`z_reference` (see below).

**`z_reference`** chooses the Z baseline for the run (the `z_range[0]` the worker starts each
z-stack from). It is one of:

- `"current"` (default) — baseline on the stage's Z position at run start (today's behavior).
- `{"z_mm": <float>}` — an explicit absolute Z baseline, validated against the stage Z limits
  (`INVALID_PARAM` / code 2001, component `stage.z`, if outside).
- `"autofocus"` — baseline on the current Z but require autofocus for this run: preflight fails
  with `INVALID_PARAM` if no AF mode is enabled (after `autofocus` overrides), or with
  `AUTOFOCUS_NOT_READY` (8002) if reflection AF has no stored reference / the contrast-AF
  controller is unattached.

`z_reference` applies to `method`, `yaml_path`, and `grid` runs identically. It replaces any Z
that would otherwise come from the stage; for wells-by-name methods (which store no Z) it is the
only Z source. A Z saved in the file (a Z-range, a Z per FOV position) does not move the stage. `z_stacking_config` ("FROM BOTTOM"/"FROM CENTER"/"FROM TOP") in the method still
governs how the stack is placed relative to that baseline.

## Method registry

A **method** is an acquisition YAML (same schema as a GUI-saved `acquisition.yaml`) stored server-side, so
clients reference it by name instead of by filesystem path (URS API-METH-001..005). Methods live in the
directory configured by `methods_dir` (default `machine_configs/acquisition_methods/`), one file per method
named `<name>.yaml`.

**Selecting wells by name.** A wellplate method may name its wells with `wellplate_scan.wells` — a range
`"A1:B3"` or comma list `"A1,A2,B1"` (a YAML list of names is also accepted and normalized to the comma
form). X/Y are derived from the plate definition and the plate's calibration, as the GUI's well selection
(same machinery as the `overrides.wells` path), so no coordinates are stored and no Z is stored. A method specifies **either** `wells` **or** `regions` (explicit
`center_mm` per region, needed for irregular/manual layouts) — providing both is rejected when the method is
parsed. `GET /v1/methods` includes the method's `wells` in its summary.

```bash
curl -X POST http://127.0.0.1:8060/v1/methods \
  -H "Content-Type: application/json" \
  -d '{"name": "daily_scan", "config": {"acquisition": {"widget_type": "wellplate"}, ...}}'

curl -X POST http://127.0.0.1:8060/v1/acquisitions \
  -H "Content-Type: application/json" \
  -d '{"method": "daily_scan"}'
```

`GET /v1/methods` returns a summary per method including `estimated_duration_s`, which is **always `null`
in this version** — it is a documented placeholder for a future duration estimator, not a bug. Deleting a
method while an acquisition is in progress is rejected with a `PROTOCOL_WRONG_STATE` fault.

## Polling guidance (URS API-POLL-005)

`GET /v1/system/status` and `GET /v1/system/heartbeat` are served from in-process state — they never make a
round-trip to the MCU or block on hardware I/O, so they are cheap to poll frequently. Recommended intervals:

| Endpoint | Recommended interval | Notes |
|----------|----------------------|-------|
| `GET /v1/system/status` | ~1 s | Cheap; use for state/current-job monitoring |
| `GET /v1/system/heartbeat` | ~5 s | Liveness only; cheaper than `/status` |
| `GET /v1/jobs/{job_id}` | 2-5 s | Job progress; `run_acquisition.py` polls every 2 s |

Short bursts above these rates are tolerated (there is no server-side rate limiting), but sustained polling
faster than ~1 Hz per client provides no additional information — state only changes on hardware/acquisition
events, not on a faster clock.

## Sending a request again (`Idempotency-Key`)

A client that lost an answer (a timeout, a dropped connection) cannot tell whether its request ran. Every `POST`
takes an `Idempotency-Key` header for that: a value of the client's own, such as a UUID, that names the request.

```bash
curl -s -X POST http://127.0.0.1:8060/v1/acquisitions \
     -H "Idempotency-Key: 3f0a6c1e-7c1b-4f0e-9d58-0c8a2b6d1e11" \
     -H "Content-Type: application/json" -d '{"method": "plate_scan"}'
```

- The same request sent again under the same key, within 60 s of its answer, gets that answer back: the same
  status, the same headers (`Location` too), the same body. Nothing runs again. The answer carries
  `Idempotent-Replayed: true`.
- After 60 s the key is forgotten, and a request under it is a new request. The answers are kept in memory: a
  restart of Squid forgets them (switching the service off and on in the window does not). Over a longer gap or
  a restart, read `GET /v1/jobs/last` and `GET /v1/jobs/{id}` and decide then.
- The answer of every request that ran is kept, a failure too. A request that failed may have done part of its
  work (a move in X and Y whose Y failed), and the client that lost the answer does not know that it failed: its
  repeat gets the same failure back and nothing runs again.
- A request that broke with an error nobody foresaw, or that was being answered when the service was switched
  off, is not run again either: for 60 s from that moment its repeat gets a `500` with a
  `HARDWARE_FAULT_INTERNAL` fault (for the first, the same status and code as the first answer, not the same
  bytes). What it did is not known, and a command that was cut off may still be running: read the state, then
  send a new key.
- Not kept is an answer that says nothing ran: a fault of the `PROTOCOL` category (a command in flight, "not
  reserved", a state that takes no commands, a body that does not fit the schema), and the redirect from a path
  with a slash at its end. The repeat runs, so a client can wait and send the same request under the same key
  until it is taken.
- A refusal of any other category is kept like a failure, also where nothing had run yet (`AUTOFOCUS_NOT_READY`,
  a file that is not found, a channel the objective does not have). Under the same key it comes back for 60 s,
  also after its cause is cured: after curing it, send the request under a new key.
- A repeat that arrives while the first request is still being answered runs nothing: `409` with a
  `PROTOCOL_REQUEST_IN_PROGRESS` (1008) fault, `scheduler_action` `RETRY`, and `Retry-After: 1`.
- A key names one request. The same key with another path or another body is refused, and nothing runs: `422`
  with a `PROTOCOL_IDEMPOTENCY_KEY_REUSED` (1007) fault. Send a new key with every new request, and the same key
  with every repeat of one.
- A key has 1 to 255 printable characters without spaces. A request without the header runs every time, as
  before. `GET`, `PUT` and `DELETE` take no notice of the header.
- With authentication on, an answer is kept for the token it was given under.
- At most 1000 answers are kept. A client that sends more than 1000 keyed requests in 60 s loses the oldest
  early.

## Limits

They hold for every request that may be answered. Where a token is required, a request without it is answered
`401` from its headers alone: nothing of its body is read or waited for. (The paths that need no token are open
to a `GET` that brings no body; anything else sent to them needs the token.)

| Limit | Value | Over it |
|-------|-------|---------|
| Size of a request's body | 1 MB | `413`, fault `PROTOCOL_BODY_TOO_LARGE` (1009). Nothing runs. |
| Requests answered at one time, open event streams among them | 32 | `503`, fault `PROTOCOL_TOO_MANY_CONNECTIONS` (1010), `scheduler_action` `RETRY`, `Retry-After: 1` |
| Time for a request's body to arrive, once its headers are in | 30 s | `408`, fault `PROTOCOL_REQUEST_TIMEOUT` (1011), and the connection is closed. Nothing runs. |

- An event stream holds its place for as long as it is open. A client that opens a new stream on every reconnect
  must close the old one.
- A place is taken when a request has arrived whole, and given back with its answer. A connection that is open
  and sends nothing holds none. A request without a body is whole with its headers: it runs also when its client
  hangs up at once. A request whose client hangs up in the middle of its body does not run, and one whose
  client hangs up right after the last byte of its body may not run either (the web server reports the client
  as gone before it hands the body on). A client that wants to send a stop and leave sends it without a body.
- A command that stops something uses none of those places, so open streams and long commands never keep it
  out: `POST /v1/jobs/{job_id}/abort`, `POST /v1/jobs/{job_id}/emergency_stop`, `POST
  /v1/imaging/illumination/off` and `POST /v1/imaging/live/stop`. They have 8 places of their own; a ninth at one
  time gets the same `503`. An `abort` holds its place until the run has stopped or its `timeout_s` is over: a
  client that gave up waiting should ask `GET /v1/jobs/{job_id}` before it sends another. The four share the 8
  places, so eight aborts that wait keep the two light commands out as well (while a run is in progress those
  two are refused in any case).
- There is no limit on how long an answer may take. A request that moves hardware (`home`, `initialize` with
  homing, a move that is waited for, `abort` with its own `timeout_s`) is answered when the hardware is done. Set
  the client's own timeout for those accordingly, and send an `Idempotency-Key` so that the request can be sent
  again after a client-side timeout.
- There is no limit on how often a client may ask (no `429`), and none on the number of open connections.

## Server-Sent Events

`GET /v1/events` streams state changes, progress updates, and job completions as they happen, so clients
that need low-latency updates don't have to poll `/v1/jobs/{id}` at all:

```bash
curl -N -H "Last-Event-Id: 0" http://127.0.0.1:8060/v1/events
```

- The stream always opens with a `session_started` event (`session_id`, `current_state`, `last_event_id`).
  For a client without a `Last-Event-Id` it carries the newest id as its own `id`: the client's starting point.
  For a client that resumes, `session_started` and `resume_gap` carry no `id`, so the client's position stays
  where it was until the events it missed arrive (a connection lost in between loses none of them).
- A subscriber receives events in the order of their ids.
- When the service stops (Squid is closed, the headless program ends) the stream sends what was published
  until then, the `SHUTTING_DOWN` state change of the headless program included, and ends.
- Sending `Last-Event-Id: <n>` replays events with id greater than `n` from the in-process buffer before
  tailing live; if the requested id has already fallen out of the buffer, a `resume_gap` event is emitted
  first so the client knows it missed events and should re-sync via `GET /v1/system/status` /
  `GET /v1/jobs/{id}`.
- Event ids are a monotonically increasing per-session sequence; there is no persistence across service
  restarts (a new `session_id` means a new sequence).

## Authentication

Bearer token auth, off by default:

- **Loopback bind** (`host` is `127.0.0.1`/`localhost`/any loopback address): auth is **off** unless you
  explicitly set `auth_enabled=true`.
- **Non-loopback bind**: auth is **mandatory** — the service refuses to start (`ServiceConfig` validation
  error) unless `auth_enabled=true` and `auth_token` is a non-empty string.

When enabled, send `Authorization: Bearer <token>` on every request except a `GET` (without a body) of the open
paths: `/v1/healthz`,
`/v1/system/auth_status`, `/openapi.json`, `/docs`, `/redoc`. A missing/invalid token yields `401` with a
`PROTOCOL_AUTH` (1004) fault. `GET /v1/system/auth_status` lets a client check whether it needs a token
before making authenticated calls.

The MCP bridge reads `SQUID_API_URL` (base URL) and `SQUID_API_TOKEN` (bearer token, optional) from the
environment — see [MCP Integration](mcp_integration.md#environment-variables).

### Programs only, not web pages

The service's clients are programs: the MCP bridge, a scheduler, a script. A web page open in a browser on the
microscope's computer can reach `127.0.0.1` as well, so two more checks apply to every request, the open paths
included. Either refusal is `403` with a `PROTOCOL_FORBIDDEN` (1005) fault, and nothing is done.

- **A request that names another site is refused.** A browser sends the site a request comes from in the
  `Origin` header. Only the service's own origin (its `/docs` page) is served. Programs send no `Origin`.
- **Without a token, the service answers only to a name of this computer.** The `Host` header must be
  `127.0.0.1`, `localhost` or another loopback address, with any port (a tunnel or a forwarded port works). A page
  whose own host name is pointed at this computer is refused by this. With a token required, the service may be
  addressed by any name.

A browser application on another origin cannot use the API directly: it needs a program on its own server that
calls the service.

## Deferred endpoints (501)

The following routes exist (for OpenAPI-schema completeness and forward compatibility) but currently return
`501 Not Implemented` with a `PROTOCOL_NOT_IMPLEMENTED` (1006) fault. Each is tracked against a URS
requirement so the compliance gap is explicit:

| Endpoint | URS id | Notes |
|----------|--------|-------|
| `POST /v1/jobs/{job_id}/emergency_stop` | API-ACQ-005 | Use `POST /v1/jobs/{job_id}/abort` for a graceful stop today |
| `POST /v1/system/shutdown` | — | No remote shutdown path yet |

Additionally, **plate-handling endpoints do not exist at all yet** (no routes registered) — tracked as
URS API-PLATE-* (loading/unloading/presence sensing). There is currently no REST equivalent; plate handling
remains GUI-only.

## Known limitations

- **GUI and API starts in the same instant**: only one of the two runs (the stage has one owner, see
  [One thing drives the stage at a time](#one-thing-drives-the-stage-at-a-time)), but an API start replaces the
  shared regions and acquisition settings before it asks for the stage. If a GUI start takes the stage in that
  instant, the API job ends as `FAILURE` (`Refused: an acquisition is running`) and the GUI's run may use regions
  or settings of the API request. Do not start runs from the GUI while a scheduler is driving the instrument
  through the API.
- **Imaging commands while the GUI starts a run**: `acquire`, `live`, channel, exposure, intensity and
  illumination commands are refused by the instrument `state`, which becomes `ACQUIRING` when a GUI-started
  run's worker begins, not at the click on Start.

## Configuration

`[CORE_SERVICE]` section in the machine `.ini` config (all keys optional; defaults shown):

```ini
[CORE_SERVICE]
enabled = true
host = 127.0.0.1
port = 8060
auth_enabled = false
auth_token =
methods_dir = machine_configs/acquisition_methods
```

| Key | Default | Notes |
|-----|---------|-------|
| `enabled` | `true` | Set `false` to disable the REST API entirely (the legacy TCP server is unaffected). `main_headless.py` then ends at once: it has nothing to serve |
| `host` | `127.0.0.1` | Bind address. Non-loopback requires `auth_enabled=true` + `auth_token` (see [Authentication](#authentication)) |
| `port` | `8060` | Bind port. Deliberately NOT 5060 (the original spec value): browsers block port 5060 (SIP) via their unsafe-port lists (`ERR_UNSAFE_PORT` in Chrome/Edge), which would make `/docs` unreachable |
| `auth_enabled` | `false` | See [Authentication](#authentication) |
| `auth_token` | `""` | Bearer token; required (non-empty) when `auth_enabled=true`. ASCII characters only: with `auth_enabled=true` the service does not start with another |
| `methods_dir` | `machine_configs/acquisition_methods` | Directory for the [method registry](#method-registry), relative to the `software/` working directory |

A value that cannot be read (a `port` that is no number) means none of the section is in use and the service
does not start: Squid's log says which value. It never starts on the part it could read, which could be a
service without the token the file asks for. When the port is taken the service does not start either: the GUI
logs it and runs on without the REST API, `main_headless.py` ends with an error.

The server starts alongside the legacy TCP control server (port 5050) when the control server is enabled —
via `python3 main_hcs.py --start-server`, or **Settings → Enable MCP Control Server** in the GUI. Both are
stopped together on GUI exit.

## See Also

- [Automation](automation.md) - `run_acquisition.py` and `curl` recipes
- [MCP Integration](mcp_integration.md) - AI-agent control via Claude Code
