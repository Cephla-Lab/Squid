# Laser autofocus in simulation

With `--simulation`, the focus camera shows what a laser autofocus sees: the two reflections of a coverslip, where they
would be for the objective in use and for where z is. Initialize, Set Reference, Measure Displacement, Move to Target and
the laser AF of an acquisition work on it. The optics are in `squid/laser_af_optics.py`.

- **The sample is in focus where z is when the focus camera first takes an image with the AF laser on.** It stays there,
  for every objective. It rises by 0.5 µm for each mm along x, so an acquisition has something to correct.
- Move z up: the spot moves to the right, gets wider and fades. Down: to the left.
- The second spot is the other surface of the coverslip (glass to air or to the immersion medium). Water is above the
  coverslip.
- The image is dark while the AF laser is off. A measurement during live view leaves the laser off, as on a microscope.

| Objective | µm per pixel | Spot alone is too faint beyond | Second spot |
|---|---|---|---|
| 10x / 0.3 | 3.86 | ± 680 µm | 29 pixels to the right |
| 20x / 0.8 | 0.948 | ± 164 µm | 117 pixels |
| 40x / 0.95 | 0.218 | ± 35 µm | 483 pixels |
| 50x / 0.8 | 0.129 | ± 19 µm | 776 pixels |
| 60x / 1.2 water | 0.124 | ± 19 µm | 1157 pixels, not visible |

The immersion medium comes from the objectives editor (Settings > Advanced > Objectives), else from a guess by the NA.

## What is not real

The objective is perfect and the beam is a clean Gaussian. The two reflections are added as brightness, without fringes.
There is no stray light and no other sample. The image of the main camera does not change with z.
On a system with a sample lift, the spot follows the focus stage and not the lift.

## Settings

The laser AF settings of a simulation are saved in the profile's `laser_af_configs_simulated` folder. Those of the real
microscope, in `laser_af_configs`, are neither read nor changed.

The beam offset is in Settings > Preferences > Development, and applies from the next image. All values can be set in
the machine .ini. Initialize again after a change of any of them. These are the defaults:

```ini
[SIMULATION]
simulated_laser_af_beam_offset_mm = 2.0      # of the laser beam from the axis of the objective
simulated_laser_af_camera_lens_mm = 50.0     # focal length of the lens in front of the focus camera
simulated_laser_af_beam_diameter_mm = 0.98
simulated_laser_af_wavelength_nm = 850.0
simulated_laser_af_coverslip_um = 170.0
simulated_laser_af_tilt_um_per_mm = 0.5      # how much the sample rises along x
simulated_laser_af_in_focus_percent = 60.0   # brightness in focus, of full scale, at the default exposure
simulated_laser_af_pixel_size_um = 2.4
simulated_laser_af_sensor_width = 3088
simulated_laser_af_sensor_height = 2064
```

## With real hardware

`simulate_laser_af_camera = true` simulates the focus camera alone. When z is real, its image stays black and laser
autofocus finds no spot: an invented spot must not move a real stage.
