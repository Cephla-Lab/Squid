# Plate viewer

A separate window that shows an acquisition saved as Zarr, while it runs or after it: the plate (or, for a
run that is not one of wells, the list of its regions), the FOVs of a well one by one or all in one picture, the
channels with their contrast, z and time. It is a web page served by a small program on the same
computer (`control/plate_viewer`), in its own process. It reads the files the acquisition saves and nothing
else, so it does not slow a run, and closing or killing it does not affect a run.

## Turn it on

**Settings > Preferences > Views > Plate Viewer > Open the plate viewer** (off by default, no restart needed).

With it on, the viewer opens when a run starts that is both:

- saved as **Zarr** (Preferences > General > File Saving Format),
- not run with saving skipped.

Runs of the wellplate tab and of the flexible tab are shown. A run of selected wells is shown on the plate, any
other run as a list of its regions (below). **Snap Images** is not handed to the viewer: the run on screen
stays. A snap saved as Zarr can be opened from the Gallery tab.

The first such run starts the viewer. A later run appears in the same window when that window is on screen;
a window that is covered or minimised is replaced by a new one in front (below). The viewer ends when Squid closes. Its window
stays open and then says **Viewer stopped**: what was already loaded can still be looked at, anything else shows
a message in place of the image. To see the run again, open it from the Gallery tab or the command line (below).

A run is shown image by image while it goes on only with the default Zarr settings: **Zarr Compression**
`fast` or `none` (Preferences > General) and **Chunk Mode** `full_frame` (Preferences > Advanced). With
`balanced` or `best` compression the planes of a z level share one growing file; the viewer then says
"Running: shown when it ends" and shows the run at its end.

## Finished runs

- **Gallery tab**: select a run; a run saved as Zarr has an **Open in plate viewer** button (also in the
  right-click menu). It works for a run that is still going on too. The run replaces the one shown in the
  viewer window; a run that starts later replaces it again. Without NDViewer and ndviewer_light, double-click
  and Enter on such a run open the plate viewer too (see [Gallery tab](gallery-tab.md)).
- **Command line**, from the `software` folder:

  ```
  python -m control.plate_viewer "D:\data\my_run_2026-12-22_10-00-00"
  ```

  The folder is the run's own folder (the one that holds `acquisition.yaml` and `plate.ome.zarr` or `zarr`). Options:
  `--port N` (default 5075; a free port is taken when it is in use), `--no-browser` (print the address only).

The window is Microsoft Edge or Google Chrome without address bar when one is installed, else a tab of the
default browser. The address is `http://127.0.0.1:5075/` and is only reachable from the same computer.

## The window

| Part | What it does |
|---|---|
| Top line | Run name, state (Acquiring, Ended, ...), where the run is, planes saved of planes planned |
| **Follow the run** | Shows each new image as it is saved. On at the start of a run. Picking a well, a FOV or a time point turns it off; the button (or `f`) turns it on again. Moving z while following keeps that z |
| Wells (or Regions) | The plate with a small picture of every imaged well; for a run that is not a plate, the list of its regions (below). Click a well. Amber border: the well being imaged. In a run with several time points the pictures of the later time points are loaded in the background (as many time points as fit in 200 MB), so the plate changes with the image when the time points are played For a run with z-stacks, **Max projection** / **Middle plane** above the plate (or `m`) chooses what the small pictures show: each FOV by its brightest values over all z planes, or by its middle z plane. A stack that is still being imaged is shown by its middle plane once that one is saved, and by its newest plane before |
| FOVs | The selected well's FOVs, laid out as on the plate. Click one to select it |
| **FOV / Whole well** | What the image shows: the selected FOV, or all the FOVs of the selected well in one picture (below) |
| Channels | Tick to show, range in camera counts (drag the two lines on the histogram or type), **Auto** sets the range from the image on screen |
| Image | Scroll to zoom, drag to move, double-click or **Fit** to fit. The pixel under the pointer is read out in camera counts. The scale bar at the bottom right follows the zoom (from the pixel size in `acquisition.yaml`; none when the run gives no pixel size) |
| z, Time | Sliders; the play button steps through the time points of the FOV on screen, at the speed chosen at the right of the time slider (1 to 20 time points per second, 5 at first). A time point is left only once its image is on screen, so playing is never faster than the images load. A run with one z plane has no z slider; a run with one time point has no time slider |

The range of a channel is set from its first image and only widens by itself (a brighter image later widens
it) until you set it by hand or press Auto; then it stays.

Keys:

| Key | |
|---|---|
| `[` `]` | z down, up |
| `,` `.` | previous, next FOV |
| `;` `'` | previous, next time point |
| `p` | play, pause the time points |
| `f` | follow the run |
| `m` | small pictures and the whole well: max projection or middle plane |
| `w` | the image shows the whole well, or the selected FOV |
| `1` to `9` | that channel alone, in grey |
| `0` | all ticked channels, in colour |
| `+` `-` | zoom |
| arrows (on the plate) | neighbouring well |

The plate's small pictures are read from the previews Squid saves of every z-stack (its middle plane and its
max projection, 8 times smaller, see [Zarr v3 Output Format](zarr-v3-format.md)). A run saved without them (an
older run, or one saved with `zarr_previews = False`) shows the middle planes only, with no switch; its
pictures are then made from the full planes, which takes longer: on a run with many time points the plate
fills in over some seconds after the run is opened.

### The whole well

**Whole well** (or `w`) puts all the FOVs of the selected well in one picture, in the place of the image, with
the same channels, contrast, zoom and time slider. It follows a run: the picture fills up FOV by FOV while the
well is imaged. The selected FOV has an outline. A click on an FOV selects it, a double click opens it (back to
**FOV**).

- The FOVs are placed by their stage positions, so FOVs that overlap do so in the picture (one lies on top
  of the other, as a rule the later one; nothing is blended or aligned). FOVs with room between them are put side by side instead; the line
  above the picture then says "not to scale" and there is no scale bar.
- The picture is made from the previews Squid saves, so one of its pixels is 8 x 8 pixels of a frame, and a
  z-stack is shown by its max projection or its middle plane, as chosen for the small pictures. The z slider is
  off meanwhile. Open an FOV for the full resolution and the single z planes.
- A well with very many FOVs is averaged down further, to at most 4096 pixels across.
- A run saved without previews is read from its full planes, which takes longer.

### The window at a new run

When a run starts, or is opened from the Gallery tab, the viewer's window is on screen or it is brought there:

- A window that is on screen (also partly, or on a second monitor) stays where it is and shows the new run.
- A window that was closed, minimised or fully covered by another window is not on screen. A new window is
  opened in front, and the old one closes itself. The new window starts with the default zoom and contrast,
  as any window does at a new run.

A browser tells a page whether it is on screen; Edge and Chrome on Windows and macOS count a fully covered
window as not on screen. Where a browser does not (Linux), a covered window stays covered, as before.

### A run that is not a plate

A run whose regions are not wells has a list of regions where the plate is: one button per region, in the order
they are imaged, with the region's small picture and its name. These are the runs of the flexible tab (R0, R1,
...), and those of the wellplate tab with **Current Position**, **Manual**, or loaded coordinates under other
names than wells. Everything else is as for a plate, with "region" for "well": the FOV tiles, **Whole region**,
following the run. The arrow keys move through the list. A region none of whose FOVs is inside the stage's
travel is not imaged and not listed.

## Try it without a microscope

```
python tools/make_demo_plate_run.py C:\temp\demo_run --wells B2:D6 --interval 0.2
python -m control.plate_viewer C:\temp\demo_run
```

The first command writes a run folder with made-up images through Squid's own Zarr writer, a plane every
0.2 s, so the second (in another terminal) can be watched following it.

## Limits

- Runs saved as Zarr, one array per FOV. Not shown: runs saved as TIFF, and runs saved as one array per
  region. That is the 6D option (`ZARR_USE_6D_FOV_DIMENSION`, off by default), which applies to the runs
  Squid does not save in the plate's folders. The Gallery offers its button for such a run too; the viewer
  then says why it does not show it.
- Monochrome 8 or 16 bit images.
- One run at a time: the window shows the run it was given last.
- One window per viewer is the rule for windows that are not looked at: a window that is covered, minimised or
  a tab in the background leaves the viewer to the window opened in its place (it closes; a browser tab that
  cannot close itself says so instead). Windows that are both on screen both stay.
- A plane whose pixels are all zero is shown as not imaged.
- The viewer needs the run's `acquisition.yaml` (written since the acquisition settings file was introduced).
- Its log: when Squid starts the viewer, `plate_viewer.log` in the acquisition history folder. A viewer started
  from the command line writes to its terminal instead.

## How it works

- `run_reader.py` reads the plan (wells or regions, FOVs, channels, z, time) from `acquisition.yaml` and single
  planes from the run's arrays: the full planes for the image of a FOV, the previews (`<fov>/preview_middle`,
  `<fov>/preview_mip`) for the plate. A run is shown as a plate when it comes from the wellplate tab and every
  region is named like a well of a plate up to 1536 wells; else as a list of regions.
- Where the arrays are is read from the disk, not from the scan mode. Squid saves a run in
  `plate.ome.zarr/<row>/<column>/<fov>` when the scan mode is Select Wells, or Load Coordinates with the
  same FOV grid in every region; any other run in `zarr/<region>/fov_<n>.ome.zarr`. The flexible tab does
  not set the scan mode, so its run made after one of those is saved in the plate's folders, a region's
  name split into letters and the rest (`R0` in `plate.ome.zarr/R/0`). The viewer reads both.
- `progress.py` finds what has been saved by looking for the plane files, which appear whole (they are written
  under another name and renamed). The run's `.done` file marks the end.
- `server.py` answers the page on 127.0.0.1 only, GET only, and refuses requests that name another host. It
  sends 16-bit values; the page sets the contrast. The whole well is one picture per channel, put together by
  the server (`/api/well`, FOV places from `run_reader.well_places`).
- `launcher.py` is Squid's side: it starts the process and hands it run folders over the process's standard
  input. When that pipe closes (Squid closed, or crashed), the viewer ends. On Windows it first lets other
  programs take the front (`AllowSetForegroundWindow`), so that the window the viewer opens is not held back.
- The page tells the server when it is not on screen (`hidden=1` with its progress requests). At a new run
  the viewer opens a window when no page on screen has asked in the last 2.5 s. Pages find each other over a
  `BroadcastChannel`: one that is not on screen and hears of another stops and closes.
- Tests: `tests/control/plate_viewer/`; `test_live_run.py` follows a whole simulated acquisition.
