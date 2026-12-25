# Sample plane search

For a sample at an unknown height above the coverslip that differs from FOV to FOV, such as cells on a gel. Laser
AF finds the coverslip, not the cells; a z-stack tall enough to hold the cells everywhere costs many planes per
FOV. With the sample plane search, each FOV is imaged at the plane where its sample is sharpest. An acquisition
runs with it when it is started from the [Cells on gel page](web-workflows.md) (the **Use Workflow** switch in
both acquisition tabs), which also shows a map of the heights and the issues of the run. The acquisition tabs
have no control of their own for it. An acquisition file (`acquisition.yaml`) that has the search runs with
it too: the next acquisition after it is loaded, once.

1. Laser AF, if it is checked, puts z on the coverslip plane. Without it the search starts from where z is.
2. Stage z visits a few heights. A frame of one channel (the acquisition's **first channel**, unless
   [another is chosen](#choosing-the-channel)) is taken at each and scored for sharpness. These frames are not
   saved.
3. z moves to the sharpest plane and the FOV is imaged there: a single plane, or a z-stack around it (see
   [Z-stacks](#z-stacks)).
4. z moves back to the plane the search started from, so that laser AF is within reach of the coverslip at the
   next FOV.

The search runs in place of Contrast AF. It is not available with the wellplate tab's Set Range (an absolute z
range), on a piezo-only z, or together with "AF per stack".

The [Cells on gel page](web-workflows.md) runs the same acquisition from a browser, with a map of the heights as
they are found.

## The laser AF reference

Set the laser AF reference once, with the top of the coverslip in focus. Over the gel nothing shows where that
is (the cells are above it and out of focus, and the laser spot looks the same there as tens of um higher), so
go where cells lie on the glass itself, next to the gel, and focus on them. Check the laser spot with
**Start Live** in the **Laser-Based Focus** tab, then press **Set Reference** in the **Laser AF** tab
(**Initialize** first only if laser AF has not been initialized yet). Every FOV then starts on the glass, and a
height the search reports is the height of the cells above the glass: the same at every sample, and the search
range can start just below 0. A reference set inside the gel, or on the cells, gives heights that mean
something else at every sample.

## Survey, then three frames per FOV

Searching the whole range takes about 27 frames. Most FOVs do not need it, because the surface of a gel is
smooth: the height of a FOV follows from the heights around it.

- **Survey.** Before anything is imaged, the whole range is searched at FOVs about 5 mm apart (**A survey FOV
  every**). Nothing is imaged at them. The survey shows in a minute or two whether the search range holds the
  sample, before the acquisition has spent an hour on it.
- **Check.** Every FOV is then imaged in the usual order. Its height is predicted from the FOVs already found
  around it in its region: a plane through up to 8 of them within 3 mm, or the FOV next door (within 1.5 mm).
  Three frames are taken: at the prediction and 3 µm either side of it. When the sharpest of the three is the
  middle one, and it is at least half as sharp as the peaks around it, that is the answer. A peak at the edge of
  the three is followed for up to two more frames.
- **Fallback.** When the check does not hold a peak, the steps within two steps of the prediction are measured,
  and when that does not hold one either, the rest of the range.

At a later time point each FOV is checked around its own height at the time point before.

## Well plates

The same on any plate, from 6 to 1536 wells, and on regions drawn by hand.

- **The survey is spread over the plate.** A well wider than the survey spacing has a survey FOV about every
  spacing inside it, spread evenly over the FOVs of the well and centred on them. Of smaller wells, those at least the spacing apart are surveyed, at their central FOV. Wells
  closer together than the spacing (a 384-well plate at 5 mm) share a survey FOV: lower the spacing to look
  into every one.
- **At most 9 survey FOVs in a well** (**and at most … per well** on the Cells on gel page,
  `survey_max_per_region` in a saved acquisition's settings; 0 for no limit). In a well that would have more
  at the spacing, such as a well of a 6-well plate, they are spread further apart, so that the survey of a
  whole plate still takes minutes.
- **A well starts from the wells around it.** The first FOV of a well that the survey did not visit starts
  around the height found in the nearest wells. That is a place to start, not a prediction to check: the steps
  around it are measured, and the rest of the range too unless they hold a peak as sharp as those wells had. A
  well that differs from its neighbours costs nothing extra, because the steps already measured are steps of
  the range. The other FOVs of the well then follow from the first.
- **Issues name the wells.** A well where no FOV has anything to focus on is reported by itself: empty, too
  dim, or cast far thicker than the range.

A FOV with no found FOV anywhere (the first FOV, without a survey) is searched over the whole range.

## Z-stacks

With a z-stack set in the acquisition tab, the stack is taken at every FOV around the plane the search found:

| Z mode | The stack |
|---|---|
| From Center | Centred on the plane found, half of it below. For cells on a gel, this one |
| From Bottom | Starts at the plane found and goes up |

The stack moves with the gel from FOV to FOV, so it can be as short as the cells are thick, instead of as tall
as the gel is uneven. The search itself costs the same with or without a stack. Set Range (an absolute z range)
does not go with the search.

A check costs three to five frames, against about 27 for the whole range at the default settings. How many FOVs
are answered by the check is in the record (`method`), and on the Cells on gel page while the acquisition runs.

## Settings

On the Cells on gel page, under **Survey the sample**: the channel, the range, the step and the survey. The
others are in an acquisition file, and their defaults in the machine's ini file. Heights are above the plane
the search starts from.

| Setting | Default | |
|---|---|---|
| Find the sample in | First channel of the acquisition | The channel the search looks in: see [Choosing the channel](#choosing-the-channel) |
| Search from / to | −6 to 150 µm | The range searched. A sample outside it is not found |
| Step | 6 µm | The z step over the range. A focus peak narrower than the step can be missed |
| Fine step | 2 µm | The step of a second pass around the sharpest plane of a search over the range; 0 for none |
| A survey FOV every | 5 mm | The spacing of the survey's FOVs; 0 for no survey |

The defaults come from the machine's ini file:

```ini
[GENERAL]
sample_plane_search_min_um = -6
sample_plane_search_max_um = 150
sample_plane_search_step_um = 6
sample_plane_search_fine_step_um = 2
sample_plane_search_save_thumbnails = True
```

Before an acquisition starts, Squid checks that the top of the range is within the z travel from where z is. It
does not know the objective's working distance: set "Search to" below it.

## What each FOV reports

`sample_plane_search.csv` in the acquisition folder has one row per search, written as it happens: the survey's
rows first, then one per FOV imaged. The log has the same, and the totals at the end.

| `outcome` | | Imaged at |
|---|---|---|
| `found` | A sharpest plane inside the range | That plane |
| `above_range` | Sharpness still rising at the top of the range | The top of the range |
| `below_range` | Sharpness still rising at the bottom of the range | The bottom of the range |
| `no_contrast` | No plane stands out: nothing in the search's channel to focus on | The predicted height, else the starting plane |

| Column | |
|---|---|
| `time` | Unix time (s) the search started |
| `phase` | `survey`, or `run` for a FOV that was imaged |
| `time_point`, `region`, `fov`, `x_mm`, `y_mm` | Where |
| `reference_z_um` | Stage z of the plane the search started from |
| `reference_ok` | `False`: laser AF failed at this FOV, so that plane is where z happened to be |
| `predicted_um` | The height predicted for the FOV; empty when there was nothing to predict it from |
| `height_um` | Where the FOV was imaged, above the starting plane |
| `z_um` | Stage z the FOV was imaged at |
| `method` | What found the plane: `check` (three frames), `window` (around the prediction) or `full` (the whole range) |
| `peak_ratio` | Sharpness of the sharpest plane over the median of the range, or over the least sharp plane when only part of the range was measured (below 1.5 over the range: `no_contrast`) |
| `peak_metric` | Sharpness at the plane found |
| `n_frames`, `search_time_s` | The cost of the search |
| `heights_um`, `metrics` | Every frame of the search in the order taken, separated by `;` |
| `thumbnail` | File name of a picture of the sharpest frame (a JPEG up to 1100 px across: a 2084 px frame at half its size), in the `sample_plane_search` folder of the acquisition |
| `thumbnail_low`, `thumbnail_high` | The camera counts the darkest and the brightest value of that picture stand for. The picture keeps the camera's whole range, on a square-root scale: value `v` (0 to 255) stands for `low + (v / 255)² × (high - low)` counts. Opened as it is, it looks brighter than the frame; the Cells on gel page shows it through a range of counts that can be set |
| `channel` | The channel the search looked in |

Heights of FOVs where laser AF failed are not used to predict other FOVs.

`acquisition.yaml` records the settings under `autofocus.sample_plane_search`, and loading it (drag and drop, or a
fluidics protocol) sets them again.
Beside them, `autofocus.sample_plane_run` says how that acquisition ran the search:
`survey_only` (its survey alone, nothing imaged) and `started_from` (the `sample_plane_search.csv` of the earlier
acquisition whose heights it started from, in place of a survey of its own). It is a record of that run: loading
the file repeats neither.

## Watching a run

The record is read while the acquisition runs by the [Cells on gel page](web-workflows.md) and by the control
server's `get_sample_plane_search_status` command ([MCP Integration](mcp_integration.md)), which an agent can
poll. Both report the same issues:

| Issue | Reported when | Level |
|---|---|---|
| `above_range` / `below_range` | 2% of the FOVs, or more, have the sample at an end of the range | problem |
| `no_contrast` | 10% have nothing to focus on (half of them: problem) | warning |
| `empty_region` | No FOV of a well has anything to focus on | warning |
| `laser_af` | Laser AF failed at 5% (at 30%: problem) | warning |
| `unpredictable` | 30% of the FOVs whose cells were found needed the whole range | warning |
| `sharpness_falling` | The focus peaks of the latest quarter are half as sharp as those of the first | warning |

A problem means images are out of focus; a warning is worth a look. During the survey the shares are of the
survey's FOVs, so a range that is too short shows before imaging starts. With more than one region the messages
name the regions, the most affected first, and the command also returns the counts and the middle height of
each region (`regions`).

## Choosing the channel

The search looks in one channel, at its exposure and illumination: the first channel of the acquisition, unless
another is chosen under **Find the sample in** (the **…** button), or **Find the cells in** on the
[Cells on gel page](web-workflows.md). Choose the channel in which the sample has structure in every FOV, such
as a nuclear stain. A FOV with nothing in that channel reports `no_contrast`.

The channel can be any channel of the objective. One that is not among the acquisition's channels is used for
the search alone: no image of it is saved, and its light reaches the sample only during the search. A channel
of the acquisition is imaged in its usual place in the order, whichever the search looks in.

Laser AF is not part of this choice: it has its own laser and camera, and finds the coverslip in the same way
whichever channels are imaged.
