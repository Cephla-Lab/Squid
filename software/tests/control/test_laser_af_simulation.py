"""Laser autofocus on the simulated focus camera: Squid's own controller, on a simulated microscope that shows the two
surfaces of a coverslip (squid/laser_af_optics.py)."""

import csv
import math
import shutil
import time
from pathlib import Path

import pytest
import serial

import control._def
import control.microscope
import control.utils
import squid.camera.utils
import squid.config
import tests.control.test_stubs as ts
from control.core.config.repository import ConfigRepository
from control.microcontroller import MCU_PINS
from control.models import LaserAFConfig
from squid.camera.simulated_focus_camera import SimulatedFocusCamera
from tests.control.test_MultiPointController import CountingTracker, select_some_configs
from tests.control.objectives_startup_harness import PRISTINE_INI, run_def

SOFTWARE_DIR = Path(__file__).resolve().parents[2]
START_Z_MM = 1.0
REAL, SIMULATED, DARK = "laser_af_configs", "laser_af_configs_simulated", "laser_af_configs_simulated_dark"


@pytest.fixture
def profile_dir(tmp_path, monkeypatch):
    """A profile of its own, on the disk: what laser AF saves is saved for real, and not in this checkout."""
    shutil.copytree(SOFTWARE_DIR / "machine_configs", tmp_path / "machine_configs")
    (tmp_path / "user_profiles" / "default").mkdir(parents=True)
    monkeypatch.setattr(control.microscope, "ConfigRepository", lambda: ConfigRepository(base_path=tmp_path))
    return tmp_path / "user_profiles" / "default"


@pytest.fixture
def build(profile_dir, monkeypatch):
    scopes = []
    # These move or light whatever they build: nothing real, also in a checkout set up for a microscope. A Prior stage
    # and an LED array have no simulation, and simulated=False builds what is not set to be simulated: a laser engine
    # too. A test that needs one of them turns it on itself, simulated.
    for name in (
        "USE_PRIOR_STAGE",
        "USE_PI_FOCUS_STAGE",
        "USE_Z_LIFT_STAGE",  # needs the PI focus stage
        "ENABLE_SPINNING_DISK_CONFOCAL",
        "USE_DRAGONFLY",
        "ENABLE_NL5",
        "ENABLE_CELLX",
        "USE_XERYON",
        "USE_OBJECTIVE_TURRET",
        "SUPPORT_SCIMICROSCOPY_LED_ARRAY",
        "RUN_FLUIDICS",
    ):
        monkeypatch.setattr(control._def, name, False)
    monkeypatch.setattr(control._def, "LASER_ENGINE", None)
    monkeypatch.setattr(control._def, "SIMULATE_FILTER_WHEEL", True)

    def no_device(*args, **kwargs):
        raise AssertionError("a test must not open a serial port")

    def build(simulated=True):
        if not simulated:
            # under the switches above: whatever else is built real does not reach a device
            monkeypatch.setattr(serial, "Serial", no_device)
        scope = control.microscope.Microscope.build_from_global_config(simulated, skip_init=True)
        scopes.append(scope)
        scope.stage.move_z_to(START_Z_MM)
        scope.stage.move_x_to(20)
        if scope.addons.piezo_stage is not None:
            scope.addons.piezo_stage.home()
        return scope

    yield build
    for scope in scopes:
        scope.close()


@pytest.fixture(params=[False, True], ids=["stage", "piezo"])
def z_drive(request, monkeypatch):
    monkeypatch.setattr(control._def, "HAS_OBJECTIVE_PIEZO", request.param)


@pytest.fixture
def stage_only(monkeypatch):
    monkeypatch.setattr(control._def, "HAS_OBJECTIVE_PIEZO", False)


def _laser_af(scope, objective, **settings):
    """The controller, initialized and with its reference where z is."""
    scope.set_objective(objective)
    laser_af = ts.get_test_laser_autofocus_controller(scope)
    laser_af.set_laser_af_properties({"search_for_spot": False, **settings})
    assert laser_af.initialize_auto()
    assert laser_af.set_reference()
    return laser_af


def _move_um(laser_af, um):
    laser_af._move_z_and_settle(um)


class TestLaserAFWorks:
    @pytest.mark.parametrize(
        "objective, um_per_pixel, tolerance",
        [("10x", 3.86, 0.1), ("20x", 0.948, 0.02), ("40x", 0.218, 0.02), ("50x", 0.129, 0.02), ("60x", 0.124, 0.02)],
    )
    def test_initialize_measures_the_um_per_pixel(self, build, stage_only, objective, um_per_pixel, tolerance):
        laser_af = _laser_af(build(), objective)
        assert laser_af.laser_af_properties.pixel_to_um == pytest.approx(um_per_pixel, rel=tolerance)

    @pytest.mark.parametrize("objective", ["20x", "40x", "50x", "60x"])
    def test_a_z_move_is_measured_and_autofocus_returns(self, build, z_drive, objective):
        laser_af = _laser_af(build(), objective)
        in_focus_um = laser_af._z_um()
        for um in (10, -10):
            _move_um(laser_af, um)
            assert laser_af.measure_displacement() == pytest.approx(um, rel=0.03)
            laser_af._move_z_to(in_focus_um)
        for um in (15, -15):
            _move_um(laser_af, um)
            assert laser_af.move_to_target(0)
            assert laser_af._z_um() == pytest.approx(in_focus_um, abs=0.5)

    def test_the_60x_has_no_spot_30_um_from_focus(self, build, stage_only):
        laser_af = _laser_af(build(), "60x")
        for um in (30, -60):
            _move_um(laser_af, um)
            assert math.isnan(laser_af.measure_displacement())  # no spot
            assert not laser_af.move_to_target(0)

    def test_the_z_search_finds_focus_below(self, build, stage_only):
        laser_af = _laser_af(build(), "60x", search_for_spot=True)
        in_focus_um = laser_af._z_um()
        _move_um(laser_af, 40)
        assert laser_af.move_to_target(0)
        assert laser_af.last_search == "found"
        assert laser_af._z_um() == pytest.approx(in_focus_um, abs=0.5)


class TestTheWrongSurface:
    """Laser autofocus goes to the other surface of the coverslip, and its check passes.

    These tests record what Squid does TODAY, on the simulation. It is not what Squid should do: the separate fix turns
    them round, so that the move ends in focus or fails. Nobody has seen it on a rig yet.
    """

    @pytest.mark.parametrize(
        "objective, start_um, end_um", [("20x", -30, -111), ("20x", -60, -111), ("40x", -60, -105)]
    )
    def test_from_below_focus(self, build, stage_only, objective, start_um, end_um):
        """The sample surface is too faint beside the other surface, which Squid takes for it (the leftmost spot)."""
        laser_af = _laser_af(build(), objective)
        in_focus_um = laser_af._z_um()
        _move_um(laser_af, start_um)
        assert laser_af.move_to_target(0)
        assert laser_af.last_correlation > laser_af.laser_af_properties.correlation_threshold
        assert laser_af._z_um() - in_focus_um == pytest.approx(end_um, abs=3)

    def test_of_the_z_search(self, build, stage_only):
        """Focus is 80 um above the start and the search looks 50 um up, so it never sees the sample surface. It looks
        200 um down, where the other surface is."""
        laser_af = _laser_af(build(), "60x", search_for_spot=True)
        in_focus_um = laser_af._z_um()
        _move_um(laser_af, -80)
        assert laser_af.move_to_target(0)
        assert laser_af.last_search == "found"
        assert laser_af._z_um() - in_focus_um == pytest.approx(-144, abs=3)


class TestTheScene:
    def test_dark_with_the_laser_off_also_after_a_measurement_in_live(self, build, stage_only):
        scope = build()
        laser_af = _laser_af(scope, "20x")
        camera = scope.addons.camera_focus
        camera.send_trigger()
        assert camera.read_frame().max() <= 4

        # Live switches the laser in its own way.
        scope.low_level_drivers.microcontroller.set_pin_level(MCU_PINS.AF_LASER, 1)
        camera.send_trigger()
        assert camera.read_frame().max() > 100
        laser_af.measure_displacement()  # switches it off when it is done, as on a rig
        camera.send_trigger()
        assert camera.read_frame().max() <= 4

    def test_live_shows_the_spot(self, build, stage_only):
        scope = build()
        live = scope.live_controller_focus
        frames = []
        scope.addons.camera_focus.add_frame_callback(lambda frame: frames.append(frame.frame.max()))
        live.start_live()
        try:
            deadline = time.time() + 10
            while len(frames) < 3 and time.time() < deadline:
                time.sleep(0.01)
        finally:
            live.stop_live()
        assert max(frames) > 100

    def test_the_sample_stays_in_focus_over_an_objective_change(self, build, stage_only):
        scope = build()
        assert _laser_af(scope, "20x").measure_displacement() == pytest.approx(0, abs=0.5)
        laser_af = _laser_af(scope, "60x")
        on_the_sensor = laser_af.laser_af_properties.x_offset + laser_af.laser_af_properties.x_reference
        assert on_the_sensor == pytest.approx(3088 / 2, abs=2)

    def test_also_with_a_changer_that_shifts_z(self, build, stage_only, monkeypatch):
        """The Xeryon changer moves the stage down for the objectives on its second position: they are longer."""
        from control.objective_changer_2_pos_controller import ObjectiveChanger2PosController_Simulation

        name = "ObjectiveChanger2PosController_Simulation"  # imported at startup, on a machine that has one
        monkeypatch.setattr(control.microscope, name, ObjectiveChanger2PosController_Simulation, raising=False)
        monkeypatch.setattr(control._def, "USE_XERYON", True)
        monkeypatch.setattr(control._def, "XERYON_OBJECTIVE_SWITCHER_POS_1", ["4x", "20x"])
        monkeypatch.setattr(control._def, "XERYON_OBJECTIVE_SWITCHER_POS_2", ["60x"])
        scope = build()
        scope.stage.move_z_to(4)
        scope.addons.objective_changer.move_to_objective("20x")
        _laser_af(scope, "20x")
        scope.addons.objective_changer.move_to_objective("60x")
        shift_mm = control._def.XERYON_OBJECTIVE_SWITCHER_POS_2_OFFSET_MM
        assert scope.stage.get_pos().z_mm == pytest.approx(4 - shift_mm, abs=1e-3)
        _laser_af(scope, "60x")

    def test_a_new_beam_offset_shows_on_the_next_frame(self, build, stage_only, monkeypatch):
        """The spot moves less with the beam nearer to the axis: 0.70 times as far at 1.5 mm as at 2 mm, with the 60x."""
        laser_af = _laser_af(build(), "60x")
        _move_um(laser_af, 10)
        assert laser_af.measure_displacement() == pytest.approx(10, rel=0.03)
        monkeypatch.setattr(control._def, "SIMULATED_LASER_AF_BEAM_OFFSET_MM", 1.5)
        assert laser_af.measure_displacement() == pytest.approx(7.0, rel=0.03)

    def test_the_sample_rises_along_x(self, build, stage_only):
        scope = build()
        laser_af = _laser_af(scope, "20x")
        scope.stage.move_x(20)  # 20 mm: 10 um
        assert laser_af.measure_displacement() == pytest.approx(-10, abs=0.3)


def test_an_acquisition_follows_the_tilted_sample(build, stage_only, monkeypatch):
    monkeypatch.setattr(control._def, "MERGE_CHANNELS", False)
    monkeypatch.setattr(control._def, "LASER_AF_SAVE_RECORD", True)
    scope = build()
    done = CountingTracker()
    mpc = ts.get_test_multi_point_controller(microscope=scope, callbacks=done.get_callbacks())
    for i, x_mm in enumerate((15.0, 20.0, 30.0)):
        mpc.scanCoordinates.add_single_fov_region(f"region_{i}", center_x=x_mm, center_y=20.0, center_z=START_Z_MM)
    select_some_configs(mpc, scope.objective_store.current_objective)
    start_x_mm, start_z_um = scope.stage.get_pos().x_mm, START_Z_MM * 1000
    laser_af = mpc.laserAutoFocusController
    assert laser_af.initialize_auto() and laser_af.set_reference()
    mpc.set_reflection_af_flag(True)

    assert mpc.run_acquisition()
    assert done.finished_event.wait(60)
    mpc.thread.join(10)

    with open(Path(mpc.base_path) / mpc.experiment_ID / "laser_af.csv") as f:
        rows = list(csv.DictReader(f))
    assert [row["ok"] for row in rows] == ["True"] * 3
    for row in rows:
        surface_um = start_z_um + 0.5 * (float(row["x_mm"]) - start_x_mm)
        assert float(row["z_after_um"]) == pytest.approx(surface_um, abs=0.5)
    mpc.close()


def _files(profile_dir, folder):
    return {p.name: p.read_bytes() for p in (profile_dir / folder).glob("*.yaml")}


class TestSettingsAreKeptApart:
    def test_a_simulated_calibration_leaves_the_real_one(self, build, profile_dir, stage_only):
        (profile_dir / REAL).mkdir()
        (profile_dir / REAL / "20x.yaml").write_text("pixel_to_um: 0.5\nx_reference: 123\nhas_reference: false\n")
        before = _files(profile_dir, REAL)

        scope = build()
        assert ts.get_test_laser_autofocus_controller(scope).laser_af_properties.pixel_to_um != 0.5
        _laser_af(scope, "20x")

        assert _files(profile_dir, REAL) == before
        assert list(_files(profile_dir, SIMULATED)) == ["20x.yaml"]

        # It is there at the next simulated start, for the window's controller and for that of a script.
        again = build()
        again.set_objective("20x")
        again._ensure_laser_af_controller()
        for laser_af in (ts.get_test_laser_autofocus_controller(again), again.laser_autofocus_controller):
            assert laser_af.laser_af_properties.has_reference
            assert laser_af.laser_af_properties.pixel_to_um == pytest.approx(0.948, rel=0.02)

    def test_a_real_focus_camera_has_the_camera_and_the_settings_it_had(self, build, profile_dir, monkeypatch):
        """The focus camera and the controller are not simulated: every part that this simulation added stays out."""
        camera = squid.camera.utils.SimulatedCamera(squid.config.get_autofocus_camera_config(), None, None)
        asked = []

        def get_camera(config, simulated=False, **kwargs):
            if config is squid.config.get_autofocus_camera_config():
                asked.append((simulated, kwargs))
                return camera
            return original(config, simulated=True, **kwargs)

        original = squid.camera.utils.get_camera
        monkeypatch.setattr(squid.camera.utils, "get_camera", get_camera)
        for name in ("SIMULATE_CAMERA", "SIMULATE_MICROCONTROLLER", "SIMULATE_OBJECTIVE_CHANGER"):
            monkeypatch.setattr(control._def, name, True)
        (profile_dir / REAL).mkdir()
        (profile_dir / REAL / "20x.yaml").write_text("pixel_to_um: 0.5\n")

        scope = build(simulated=False)

        assert asked == [(False, {})]
        assert scope.addons.camera_focus is camera
        scope.set_objective("20x")
        laser_af = ts.get_test_laser_autofocus_controller(scope)
        assert laser_af.laser_af_properties.pixel_to_um == 0.5
        laser_af.update_threshold_properties({"correlation_threshold": 0.9})
        assert b"correlation_threshold: 0.9" in _files(profile_dir, REAL)["20x.yaml"]
        assert not (profile_dir / SIMULATED).exists() and not (profile_dir / DARK).exists()
        scope.config_repo = ConfigRepository(base_path=profile_dir.parent.parent)
        assert scope.config_repo.laser_af_folder == REAL


class TestOnlyTheFocusCameraIsSimulated:
    """A real stage must not follow a made-up spot."""

    @pytest.fixture
    def scope(self, build, profile_dir, monkeypatch, stage_only):
        # A reference from a full simulation
        scope = build()
        _laser_af(scope, "20x", search_for_spot=True)
        monkeypatch.setattr(control.microscope, "_z_is_simulated", lambda simulated: False)
        return build()

    def test_dark_and_z_does_not_move(self, scope, profile_dir, monkeypatch):
        scope.set_objective("20x")
        laser_af = ts.get_test_laser_autofocus_controller(scope)
        moves = []
        for name in ("move_z", "move_z_to"):
            monkeypatch.setattr(scope.stage, name, lambda *args, **kwargs: moves.append(args))

        assert not laser_af.laser_af_properties.has_reference
        assert not laser_af.move_to_target(0)
        assert not laser_af.initialize_auto()
        assert not laser_af.set_reference()
        scope.addons.camera_focus.send_trigger()
        assert scope.addons.camera_focus.read_frame().max() <= 4
        assert moves == []
        assert _files(profile_dir, DARK) == {}

    def test_dark_also_for_settings_that_take_anything_for_a_spot(self, scope, monkeypatch):
        scope.set_objective("20x")
        laser_af = ts.get_test_laser_autofocus_controller(scope)
        laser_af.set_laser_af_properties({"search_for_spot": True})
        monkeypatch.setattr(control.utils, "LASER_AF_MIN_SPOT_SNR", 1)
        moves = []
        for name in ("move_z", "move_z_to"):
            monkeypatch.setattr(scope.stage, name, lambda *args, **kwargs: moves.append(args))
        for _ in range(5):
            assert not laser_af.initialize_auto()
            assert not laser_af.set_reference()
        assert moves == []

    def test_dark_also_with_another_repository(self, scope, tmp_path):
        scope.config_repo = ConfigRepository(base_path=tmp_path)
        assert scope.config_repo.laser_af_folder == DARK

    def test_it_is_decided_from_how_the_microscope_was_built(self, build, monkeypatch):
        asked = []
        monkeypatch.setattr(control.microscope, "_z_is_simulated", lambda simulated: asked.append(simulated))
        for name in ("CAMERA", "MICROCONTROLLER", "OBJECTIVE_CHANGER", "LASER_AF_CAMERA"):
            monkeypatch.setattr(control._def, f"SIMULATE_{name}", True)
        build(simulated=False)
        assert asked == [False]

    @pytest.mark.parametrize(
        "flags, all_simulated, expected",
        [
            ({}, True, True),
            ({}, False, False),
            ({"SIMULATE_MICROCONTROLLER": True}, False, True),
            ({"USE_PI_FOCUS_STAGE": True, "SIMULATE_MICROCONTROLLER": True}, False, False),
            ({"USE_PI_FOCUS_STAGE": True, "SIMULATE_PI_FOCUS_STAGE": True}, False, False),  # the piezo is real
            ({"USE_PI_FOCUS_STAGE": True}, True, True),
            ({"USE_PRIOR_STAGE": True}, True, False),  # Squid has no simulated Prior stage
        ],
    )
    def test_when_z_is_simulated(self, monkeypatch, flags, all_simulated, expected):
        for name, value in flags.items():
            monkeypatch.setattr(control._def, name, value)
        assert control.microscope._z_is_simulated(all_simulated) is expected


class TestMachineSettings:
    """The [SIMULATION] section of the machine .ini, read at startup."""

    NAMES = ("BEAM_OFFSET_MM", "WAVELENGTH_NM", "TILT_UM_PER_MM", "SENSOR_WIDTH")

    def _read(self, tmp_path, **settings):
        ini = tmp_path / "with_simulation.ini"
        lines = [f"{name} = {value}" for name, value in settings.items()]
        ini.write_text("\n".join([PRISTINE_INI.read_text(), "[SIMULATION]", *lines, ""]))
        values = ", ".join(f"d.SIMULATED_LASER_AF_{name}" for name in self.NAMES)
        run = run_def(tmp_path, ini=ini, extra_report_expr=f"[{values}]")
        assert run.returncode == 0, run.output
        return run

    def test_the_defaults(self, tmp_path):
        assert self._read(tmp_path).report["extra"] == [2.0, 850.0, 0.5, 3088]

    def test_values_of_the_machine(self, tmp_path):
        run = self._read(
            tmp_path,
            simulated_laser_af_beam_offset_mm="1.5  # of the new module",
            simulated_laser_af_wavelength_nm=905,
            simulated_laser_af_tilt_um_per_mm=0,
            simulated_laser_af_sensor_width=1920,
        )
        assert run.report["extra"] == [1.5, 905, 0, 1920]

    @pytest.mark.parametrize("value", ["two", "0", "-1", "nan", "true"])
    def test_a_value_that_cannot_be_is_not_taken(self, tmp_path, value):
        run = self._read(tmp_path, simulated_laser_af_beam_offset_mm=value, simulated_laser_af_wavelength_nm=905)
        assert run.report["extra"] == [2.0, 905, 0.5, 3088]
        assert "simulated_laser_af_beam_offset_mm" in run.output


def test_a_simulated_microscope_has_this_camera(build):
    assert isinstance(build().addons.camera_focus, SimulatedFocusCamera)


def test_another_repository_keeps_the_simulated_settings_apart(build, tmp_path):
    scope = build()
    scope.config_repo = ConfigRepository(base_path=tmp_path)
    assert scope.config_repo.laser_af_folder == SIMULATED


def test_the_repository_reads_and_writes_the_real_settings_unless_told(tmp_path):
    (tmp_path / "user_profiles" / "other").mkdir(parents=True)
    repo = ConfigRepository(base_path=tmp_path)
    repo.save_laser_af_config("other", "20x", LaserAFConfig(pixel_to_um=0.5))
    assert (tmp_path / "user_profiles" / "other" / REAL / "20x.yaml").exists()
    repo.laser_af_folder = SIMULATED
    assert repo.get_laser_af_config("20x", profile="other") is None
