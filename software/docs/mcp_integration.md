# MCP Integration for Squid Microscope

This document describes how to use the Model Context Protocol (MCP) integration to control the Squid microscope from Claude Code or other MCP-compatible AI agents.

## Architecture

```
┌─────────────┐     stdio      ┌──────────────────┐     TCP:5050     ┌─────────────────────────┐
│ Claude Code │ ◄────────────► │ MCP Server       │ ◄──────────────► │ MicroscopeControlServer │
│             │                │ (mcp_microscope_ │                  │ (runs inside GUI)       │
│             │                │  server.py)      │                  │                         │
└─────────────┘                └──────────────────┘                  └────────────┬────────────┘
                                                                                  │
                                                                                  ▼
                                                                     ┌─────────────────────────┐
                                                                     │ Microscope Hardware     │
                                                                     │ (stage, camera, etc.)   │
                                                                     └─────────────────────────┘
```

1. **Claude Code** connects to the MCP server via stdio
2. **MCP Server** (`mcp_microscope_server.py`) translates MCP tool calls to TCP commands
3. **MicroscopeControlServer** (`control/microscope_control_server.py`) runs inside the GUI process and executes commands on the microscope

## Setup

### Option A: Launch from GUI (Recommended)

1. Start the Squid GUI
2. *(Optional)* Go to **Settings → Set Anthropic API Key...** and enter your API key (get one from [console.anthropic.com](https://console.anthropic.com/settings/keys)). If you are already logged into claude.ai, you can skip this step.
3. Go to **Settings → Launch Claude Code**
4. If Claude Code is not installed, you'll be prompted to install it automatically
5. A terminal will open with Claude Code running in the correct directory

This automatically:
- Starts the MCP control server (on-demand)
- Passes the API key if one is set (via a temporary launcher script that keeps it out of command-line arguments; the key is set as an environment variable for the Claude Code process)
- Configures the MCP connection
- Pre-approves all microscope commands

**Authentication:** Claude Code supports two authentication methods:
- **claude.ai login** (OAuth) — If you are already logged in via `claude login`, no API key is needed
- **API key** — Set via **Settings → Set Anthropic API Key...**; cached locally in `cache/claude_api_key.yaml` and persists across restarts

### On-Demand Control Server

The MCP control server does **not** start automatically when the GUI launches. It starts when:

| Action | Result |
|--------|--------|
| **Settings → Launch Claude Code** | Auto-starts server, then launches Claude Code |
| **Settings → Enable MCP Control Server** | Manually start/stop the server |

This improves security by only running the server when needed.

### Pre-configured Permissions

The repository includes `.claude/settings.json` which pre-approves all squid-microscope MCP commands. This means Claude Code won't ask for permission each time you run a microscope command.

If you need to customize permissions, create `.claude/settings.local.json` (gitignored) to override the defaults.

### Option B: Manual Configuration

Create a `.mcp.json` file in the `software` directory:

```json
{
  "mcpServers": {
    "squid-microscope": {
      "command": "python3",
      "args": ["/path/to/Squid-microscope/software/mcp_microscope_server.py"]
    }
  }
}
```

Then start Claude Code from the `software` directory:
```bash
cd /path/to/Squid-microscope/software
claude
```

### Verify Connection

In Claude Code, test the connection with:
```
microscope_ping
```

### Enable Python Exec (Optional)

The `python_exec` command is disabled by default for security. To enable it:

1. In Squid GUI, go to **Settings → Enable MCP Python Exec**
2. Read and accept the security warning
3. The setting resets to disabled when the GUI restarts

## Available Commands

> **Note:** When accessed via MCP (e.g., from Claude Code), commands are exposed with a `microscope_` prefix. For example, `ping` becomes `microscope_ping`, `move_to` becomes `microscope_move_to`, etc.

### Status & Position

| Command | Description |
|---------|-------------|
| `ping` | Check if server is running |
| `get_status` | Get comprehensive microscope status |
| `get_position` | Get current XYZ stage position (mm) |

### Stage Movement

| Command | Parameters | Description |
|---------|------------|-------------|
| `move_to` | `x_mm`, `y_mm`, `z_mm`, `blocking` | Move to absolute position |
| `move_relative` | `dx_mm`, `dy_mm`, `dz_mm`, `blocking` | Move by relative amount |
| `home` | - | Home all axes (X, Y, Z) |
| `move_to_loading_position` | - | Move to the loading position, as the Stage Utils button does; replies once the stage has stopped |
| `return_from_loading_position` | - | Go back to the XY the stage was at before loading (by way of the scanning position), raise the Z lift and lower the objective; replies once the stage has stopped |

The two loading position commands are for automation such as a robot loading plates: they never show a dialog, and
the GUI follows them (button, live view, Z lift lock). They are refused while something else holds the stage (an
acquisition, a `move_to` / `move_relative` or a home), the Z lift is moving, an objective swap is running, or another
move to or from the loading position is running. A command to where the stage already is replies `moved: false`.
After a move that failed (the stage stopped somewhere on the way), or once something else moved the stage away from
the loading position, `move_to_loading_position` is refused until `return_from_loading_position` has brought the
stage back. `return_from_loading_position` replies
`returned_to_pre_loading_xy: false` when no earlier XY was known and the stage stopped at the scanning position.
A move that lowers and raises a Z lift can take a while: a TCP client should wait a little over 3 minutes for the
reply (the server gives up waiting after 180 s and replies with a timeout error; the MCP bridge waits 200 s).

One thing drives the stage at a time. `move_to`, `move_relative`, `home` and the acquisition commands below are
refused while an acquisition is running, while a move to or from the loading position is running, while the stage is at the loading
position, or while the stage is homing. The error says what holds the stage, e.g.
`Refused: the stage is at the loading position (return from it first)`. A move sent with `blocking: false` holds the
stage until the stage reports it stopped.

### Imaging

| Command | Parameters | Description |
|---------|------------|-------------|
| `start_live` | - | Start live camera preview |
| `stop_live` | - | Stop live preview |
| `acquire_image` | `save_path` | Capture single image |
| `acquire_laser_af_image` | `save_path`, `use_last_frame` | Get laser autofocus camera image |
| `acquire_burst` | `count`, `save_dir`, `interval_ms`, `prefix`, `keep_light_on` | Capture a series of frames at the current position |
| `autofocus` | `n_planes`, `step_um`, `measure`, `save_dir` | Contrast autofocus at the current position |

`acquire_burst` takes `count` frames (1 to 1000) at the current position, with the current channel and exposure,
and saves them as `<save_dir>/<prefix>_<index>.tiff`. `save_dir` is an absolute path and is created if it is
missing. `<index>` has four digits and starts at `0000`; a file with the same name is overwritten. `prefix`
defaults to `burst`. `interval_ms` (0 to 60000) is the shortest time from the start of one frame to the start of
the next; `0` (the default) means as fast as possible. A frame that takes longer than the interval delays the
frames after it. The reply has `frames` (each with `path` and `time_s`, the time from the first frame),
`position`, `channel`, `exposure_ms`, `stopped_early` and `light_kept_on`.

By default the light is on only for each exposure, as for `acquire_image`. With `keep_light_on` set to `true`, the
light goes on one time before the first frame and off after the last frame. Use it for a higher frame rate with a
light source that is slow to switch (a laser engine with serial control can need more than 100 ms for each
switch). The sample then gets light for the whole burst, also between the frames, so it bleaches more.
`keep_light_on` works in the software trigger mode only.

The files are written in a second thread while the next frames are taken. If the disk is slower than the camera,
the frames wait in memory (at most about 1 GB) and then the camera waits; no frame is dropped.

The command returns when the burst has ended and all files are written, so the client must wait longer than the
burst lasts (the MCP bridge waits 30 seconds for a reply). It is refused while an acquisition runs, live view is on, or another burst runs. In
an [agent session](agent-session.md), a take over or the end of the session stops the burst before the next frame
(`stopped_early` is `true`). With no session, nothing stops a burst before its last frame.

`autofocus` runs the contrast autofocus of Squid (the sweep of the Autofocus button) and moves to the sharpest
plane. The planes are around the current Z: `n_planes` steps (3 to 50, default 10) of `step_um` (default 1.524).
The frames stay in memory and the measure is taken on the centre of the image, so the command needs about the
time of `n_planes` images. The sweep stops early when the measure falls clearly below its largest value.

`measure` selects the focus measure for this call: `LAPE`, `GLVA` or `TENENGRAD`. With no `measure`, the setting
`focus_measure_operator` of Squid is used. With `save_dir` (an absolute path), the part of each plane that the
measure used is saved there as `plane_<index>.tiff`, after the sweep.

The reply has `z_mm` (the Z after the autofocus), `moved_um`, `planes` (from below; each with `z_mm`,
`focus_measure`, and `path` when `save_dir` was given), `best_index`, `measure`, `stopped_early` and `seconds`.
The command is refused while an acquisition or another autofocus runs. Live view is stopped for the sweep and
started again. The values of the Autofocus panel of the window do not change. If the camera gives no frame, the
stage goes back to its start Z and the command fails.

### Channel & Illumination

| Command | Parameters | Description |
|---------|------------|-------------|
| `get_channels` | - | List available channels for current objective |
| `set_channel` | `channel_name` | Set active imaging channel |
| `set_exposure` | `exposure_ms`, `channel` | Set camera exposure. With `channel`: the value of that channel, saved in the profile |
| `set_illumination_intensity` | `channel`, `intensity` | Set illumination (0-100%) of the channel, saved in the profile |
| `turn_on_illumination` | - | Turn on current channel illumination |
| `turn_off_illumination` | - | Turn off all illumination |

### Objectives

| Command | Parameters | Description |
|---------|------------|-------------|
| `get_objectives` | - | List available objectives |
| `get_current_objective` | - | Get current objective |
| `set_objective` | `objective_name` | Switch objective |

### Multi-Point Acquisition

| Command | Parameters | Description |
|---------|------------|-------------|
| `run_acquisition` | `wells`, `channels`, `nx`, `ny`, `wellplate_format`, `overlap_percent` | Run automated well plate scan |
| `run_acquisition_from_yaml` | `yaml_path`, `wells`, `base_path` | Run acquisition from saved YAML config |
| `get_acquisition_status` | - | Check acquisition progress |
| `abort_acquisition` | - | Stop running acquisition |

> For scripted automation, see [Automation](automation.md).

### Performance

| Command | Parameters | Description |
|---------|------------|-------------|
| `set_performance_mode` | `enabled` | Toggle performance mode (faster, less RAM) |
| `get_performance_mode` | - | Check performance mode state |

### Direct Python Access

| Command | Parameters | Description |
|---------|------------|-------------|
| `python_exec` | `code` | Execute Python with direct access to all microscope objects |
| `get_python_exec_status` | - | Check if python_exec is enabled |

> **Note:** `python_exec` is disabled by default. Enable it via **Settings → Enable MCP Python Exec** in the GUI.

**Available objects in `python_exec`:**
- `microscope` - Main Microscope instance
- `stage` - microscope.stage (shortcut)
- `camera` - microscope.camera (shortcut)
- `live_controller` - microscope.live_controller
- `objective_store` - microscope.objective_store
- `multipoint_controller` - MultiPointController
- `scan_coordinates` - ScanCoordinates
- `gui` - GUI reference
- `np` - numpy module

**Special variables:**
- `result` - Set to return JSON-serializable data
- `image` - Set to ndarray to auto-save and return path

## Examples

> **Note:** The examples below show MCP tool calls as you would describe them to Claude Code. They are not raw Python - Claude Code translates these into the appropriate MCP protocol messages.

### Basic Imaging

```
# Get current position
microscope_get_position()

# Move to a specific location
microscope_move_to(x_mm=50.0, y_mm=25.0)

# Set channel and acquire image
microscope_set_channel(channel_name="Fluorescence 488 nm Ex")
microscope_set_exposure(exposure_ms=100)
microscope_acquire_image(save_path="/path/to/image.tiff")
```

### Well Plate Scanning

```
# Scan wells A1-B2 with multiple fluorescence channels
microscope_run_acquisition(
    wells="A1:B2",
    channels=["Fluorescence 488 nm Ex", "Fluorescence 561 nm Ex"],
    nx=2,
    ny=2,
    wellplate_format="96 well plate",
    overlap_percent=10
)

# Check progress
microscope_get_acquisition_status()
```

### Direct Python Access

```
# Explore available objects
microscope_python_exec(code="result = dir(microscope)")

# Get position using direct access
microscope_python_exec(code="""
pos = stage.get_pos()
result = {'x': pos.x_mm, 'y': pos.y_mm, 'z': pos.z_mm}
""")

# Acquire and return image
microscope_python_exec(code="""
image = microscope.acquire_image()
result = f"Acquired {image.shape}, mean={image.mean():.1f}"
""")
# Then use Read tool on returned image_path to view it

# Complex operations
microscope_python_exec(code="""
# Access any nested object
af_camera = microscope.addons.camera_focus
if af_camera:
    result = {'has_af': True, 'methods': [m for m in dir(af_camera) if not m.startswith('_')]}
else:
    result = {'has_af': False}
""")
```

## Protocol Details

The TCP protocol uses newline-delimited JSON:

**Request:**
```json
{"command": "move_to", "params": {"x_mm": 50.0, "y_mm": 25.0}}
```

**Response (success):**
```json
{"success": true, "result": {"moved_to": {"x_mm": 50.0, "y_mm": 25.0, "z_mm": 1.2}}}
```

**Response (error):**
```json
{"success": false, "error": "Error message here"}
```

## Troubleshooting

### "API Key Not Set" when launching Claude Code
- Go to **Settings → Set Anthropic API Key...** to enter your key
- Get a key from [console.anthropic.com](https://console.anthropic.com/settings/keys)
- The key is cached locally and persists across restarts

### "Auth conflict" warning in Claude Code
- This occurs when you have both an API key and an existing claude.ai login
- Claude Code will use the API key; the warning is informational and can be ignored

### "Cannot connect to microscope"
- Ensure the Squid GUI is running
- Enable the control server via **Settings → Enable MCP Control Server** (or use **Launch Claude Code** which auto-starts it)
- Verify port 5050 is not blocked

### Command timeout
- Long acquisitions may exceed the default 30s timeout
- Check `get_acquisition_status` for progress on running scans

### "Channel not found"
- Channel names are objective-specific
- Use `get_channels` to list available channels for current objective
