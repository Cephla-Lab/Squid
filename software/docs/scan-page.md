# Scan a plate from the browser

The scan page runs a saved method on a plate: choose the method and the wells, name the plate, press **Start scan**.
It is served by the core service ([API reference](core-service-api.md)) at `http://127.0.0.1:8060/scan`, with the Squid
window (`main_hcs.py --start-server`) or without it (`main_headless.py`).

To try it without a microscope: `python3 main_headless.py --simulation`. The simulated plate has cells that are sharp at
one height only, so finding the focus can be tried too. (`main_hcs.py --simulation` shows noise: no focus is found.)

A method is the `acquisition.yaml` that Squid saves with every wellplate run. Put a copy in
`machine_configs/acquisition_methods/` (`[CORE_SERVICE] methods_dir`); the file's name is the method's name.

## The focus

It is automatic. Before a scan, in the first well (then the middle and the last one, if there is nothing to focus on):

1. With a stored laser autofocus reference for the objective, laser autofocus goes to it. The height is checked on
   images 30 µm up and down. If the image there is less than half as sharp as the best one (another kind of plate,
   say), the focus of the images is taken instead and **replaces the stored reference**.
2. Otherwise images are taken 100 µm up and down from where Z is (50 µm for an objective of NA 1.0 or more), in the
   method's first fluorescence channel, and Z goes to the sharpest height. Where there is laser autofocus, its
   reference is stored there.

During the scan laser autofocus holds the focus in every field of view. Without it, Squid's autofocus on the images
does, every third field, for single planes and stacks from the centre only.

If there is no clear focus, Z goes back, **nothing is scanned**, and the page asks for a person.

**Check focus** finds it without scanning. **Live** with the step buttons (50 µm at most at a time) adjusts it, and
**Use this focus** takes the height of now for the next scan. After that scan the focus is automatic again.

The live light goes off 10 s after the last page stopped looking.

## Limits

- Z must be within the search range of the focus when a scan starts, as it is after a scan of a similar plate. After a
  start of the microscope, bring it near the focus once.
- Nothing checks that a plate is loaded, or that the objective has room for the search. Check 100 µm with your
  objectives and plates before leaving it unattended.
- The stack of a method that goes from the bottom starts at the focus.
- The page says when the method needs another objective, and changes it when asked. It does not change the binning.
- The free disk space is not compared with the size of the scan.

## Requests

| | |
|---|---|
| `GET /v1/scan` | Phase (`IDLE`, `FOCUSING`, `FOCUS_READY`, `FOCUS_FAILED`, `SCANNING`, `DONE`, `STOPPED`, `FAILED`), message, focus, job |
| `POST /v1/scan` | `method`, `plate_name`, and optionally `wells`, `operator`, `output_path`, `focus` (`automatic`, or `as_is`: Z and autofocus as they are) |
| `POST /v1/scan/stop` | Stops the search for the focus or the scan |
| `POST /v1/focus/check`, `/step`, `/use`, `/forget` | As the buttons |
| `POST /v1/live`, `GET /v1/live/frame?after=N` | Live on or off; the newest frame after number N as a JPEG |
| `GET /v1/scan/options` | Methods, plate formats, channels |
