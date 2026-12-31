"""A plate viewer in the browser, in its own process.

    python -m control.plate_viewer <run folder>

serves one page on 127.0.0.1 that shows an acquisition saved as Zarr while it runs, or after it: a plate map (a
list of regions for a run that is not one of wells), the selected well's FOVs, channels with contrast, z and time. The server reads the run folder and nothing else: the
plan from acquisition.yaml, progress from the plane files that exist, the end from the .done file. Squid sends
it nothing during a run and it never writes to the run folder. docs/plate-viewer.md has the details.
"""
