# When an image cannot be saved

An acquisition saves its images behind itself, in a separate process. When a save fails because of the disk or
the drive (the disk is full, a network share or USB drive is gone, a file is locked), the acquisition does not
end and the image is not lost.

## What happens

1. The save is made again after 0.5 s, 2 s and 5 s. A short refusal ends here; only the log shows it.
2. If it still fails, the acquisition **pauses before the next FOV**. The image and those taken after it wait in
   memory. The lights the acquisition holds are released, so lasers may idle off.
3. The save is made again every 10 s, for as long as it takes.
4. When it goes through, the acquisition **goes on by itself**: the lights are taken again (the laser engine is
   waited for) and the next FOV is imaged.

While it is paused a window says where Squid cannot save, why, since when, and how many images are waiting. Free
some space, plug the drive back in or bring the share back, and the run continues.

The same applies to the folder of a new time point and to `coordinates.csv`, and at the end of the acquisition:
it does not end before its last images are saved.

## Giving up

**Stop the acquisition** in that window (or the usual Abort button, or `abort_acquisition` from a script). The
images that are not saved are lost. There is no "skip this image and go on".

## `.done`

A folder gets its `.done` file only when everything in it is saved. A time point whose save succeeded after a
pause gets it then. A time point with an image missing (the acquisition was stopped while paused, or the save
failed for a reason that trying again cannot cure) gets none, and neither does the acquisition's folder.

## What is not retried

A failure that trying again cannot cure ends the acquisition with an error, as before: a fault in the software
(a wrong index, a missing setting).

A multi-page TIFF file cannot be larger than 4 GB. An acquisition whose files could get there (z-levels x
channels x the size of one image, without counting on compression) is refused when it is started, with a
message that says what to change.

## For scripts

`get_acquisition_status` returns `saving`: `state` is `ok`, `retrying`, `held` or `no_progress` (a save has not
returned for two minutes: the drive may not be answering), with `since`, `error` and `images_waiting`. With Slack
error notifications on, one message is sent when the acquisition pauses and one when it goes on.

## Settings

In `control/_def.py`: `SAVE_RETRY_WAITS_S` (default `[0.5, 2.0, 5.0]`), `SAVE_HOLD_RETRY_INTERVAL_S` (10 s),
`SAVE_NO_PROGRESS_AFTER_S` (120 s). "Throttle Timeout" in Preferences no longer ends a wait for the saves; it is
how often a warning is logged while the acquisition waits.

## Limits

- If the save process itself dies, the images it held are lost. The acquisition ends with an error and the
  folders concerned get no `.done`.
- A FOV with more images than the save queue has room for (10 images or 2000 MiB by default) can be paused
  between two of its images. It is not imaged again; after a long pause its focus may have drifted.
- Without a separate save process (`Acquisition.USE_MULTIPROCESSING = False`) a save gets the quick attempts
  only; if it still fails the acquisition ends.
