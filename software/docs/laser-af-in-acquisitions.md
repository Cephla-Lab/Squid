# Laser AF in acquisitions

## The laser AF record of an acquisition

With `laser_af_save_record` on (it is off by default), an acquisition with laser AF writes `laser_af.csv` in its
experiment folder: one row per laser AF call, written as it happens, so a run that ends early keeps its rows. The
per-FOV laser AF has an empty `channel`; a Z First "AF per stack" row names the channel.

| Column | |
|---|---|
| `time` | Unix time (s) the call started |
| `time_point`, `region`, `fov`, `channel` | Where |
| `x_mm`, `y_mm` | Stage position |
| `z_before_um`, `z_after_um` | Focus height before and after: stage z, plus the piezo when laser AF moves the piezo (µm) |
| `displacement_um` | The call's first measurement, where z was before any search (`nan`: no spot there) |
| `z_search` | The z search for a lost spot (a laser AF setting of the objective): empty when none ran, `found`, `not found`, or `rejected` (every surface it went to failed the alignment check) |
| `z_search_found_um` | Where the search saw the spot of the last surface it went to, in laser AF z: the piezo, else the stage (`nan`: it went to none) |
| `correlation` | The alignment check of the last move (`nan`: not reached) |
| `ok` | Laser AF succeeded |
| `target_um` | The region's laser AF offset |
| `af_time_s` | How long the call took |

At the end it writes `laser_af_summary.json` next to it, and the same in the log, one entry per time point of the
per-FOV rows: `n`, `ok`, `abs_displacement_um_p95` / `_max`, and `focus_surface`, a quadratic fit
z(x, y) of the reference plane (`z_after_um - target_um` of the FOVs where laser AF succeeded):

| `focus_surface` | |
|---|---|
| `centre_z_um` | The fit at the centre of the FOVs' bounding box (`centre_x_mm`, `centre_y_mm`) |
| `dome_um` | Peak-to-peak of the fit over the FOVs |
| `residual_rms_um` | RMS of the FOVs about the fit |
| `model`, `n_points` | `quadratic`; `plane` or `constant` when the FOVs cannot hold a quadratic (fewer than 6, or in a line) |

After a search `z_after_um` is where z ended: at the target when the search ended on a surface that passed the
alignment check, back at `z_before_um` otherwise.

Comparing `centre_z_um` and `dome_um` between the rounds of a fluidics protocol shows how the coverslip moved.

```ini
[GENERAL]
laser_af_save_record = true    # laser_af.csv and laser_af_summary.json (default off)
laser_af_save_frames = true    # also every call's focus-camera frame (default off; needs laser_af_save_record)
```

With `laser_af_save_frames` each call also saves the focus-camera frame it ended on (the alignment check's frame
after a successful move, the frame where the spot was lost otherwise: after a search that found nothing, the frame of
the last position searched) to `laser_af_frames/<time point>/`, as a BMP (a TIFF when the focus camera is not 8-bit): 0.4 MB for a 1536 × 256 crop, about 350 MB for 900 FOVs. Saving one takes about a millisecond, on the acquisition
thread, as the focus-camera image of a failed laser AF already is.
