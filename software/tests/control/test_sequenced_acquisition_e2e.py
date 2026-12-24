"""End to end, in simulation: a hardware-sequenced acquisition must deliver exactly the image set a
software-sequenced one does - same count, same order, same z / channel / file ids - through the
real MultiPointWorker, the simulated controller's sequencer and the simulated camera."""

import json
import multiprocessing
import os
import threading
import xml.etree.ElementTree as ET

import numpy as np
import pandas as pd
import pytest

import control._def
import control.core.job_processing as job_processing
import control.core.live_controller
import control.core.multi_point_worker as multi_point_worker
import control.microcontroller
import control.microscope
import control.sequencer_sim
import squid.config
import squid.filter_wheel_controller.utils
import squid.stage.cephla
import tests.control.test_stubs as ts
from control.core.laser_auto_focus_controller import LaserAutofocusController
from control.core.multi_point_utils import MultiPointControllerFunctions
from control.piezo import PiezoStage
from control.sequencer_program import SeqError, SeqState, StackAxisType
from squid.config import FilterWheelConfig, FilterWheelControllerVariant

FLUORESCENCE = ["Fluorescence 405 nm Ex", "Fluorescence 488 nm Ex"]
NZ = 3
DZ_UM = 1.5
# What the controller steps a piezo stack by per layer: whole DAC counts (327 of 327.675 on the 300 um piezo). A
# sequenced stack's frames are recorded there; the software stack's, at the z each plane was asked for.
STEP_UM = int(65535 * DZ_UM / control._def.OBJECTIVE_PIEZO_RANGE_UM) * control._def.OBJECTIVE_PIEZO_RANGE_UM / 65535


class Tracker:
    def __init__(self):
        self.finished = threading.Event()
        self.images = []  # (z_index, channel name, file_id, z_piezo_um), in arrival order
        self.full = []  # (time_point, region, fov, z_index, channel name), in arrival order
        self.infos = []  # every CaptureInfo, in arrival order
        self.interventions = []  # messages asking the user to step in
        self.root = None  # the experiment folder, once the run has finished

    def callbacks(self) -> MultiPointControllerFunctions:
        return MultiPointControllerFunctions(
            signal_acquisition_start=lambda *a: None,
            signal_acquisition_finished=lambda *a: self.finished.set(),
            signal_new_image=self._image,
            signal_current_configuration=lambda *a: None,
            signal_current_fov=lambda *a: None,
            signal_overall_progress=lambda *a: None,
            signal_region_progress=lambda *a: None,
            signal_user_intervention_needed=self.interventions.append,
        )

    def _image(self, frame, info):
        self.images.append((info.z_index, info.configuration.name, info.file_id, info.z_piezo_um))
        self.full.append((info.time_point, info.region_id, info.fov, info.z_index, info.configuration.name))
        self.infos.append(info)


@pytest.fixture
def sequencing_setup(monkeypatch):
    monkeypatch.setattr(control._def, "MERGE_CHANNELS", False)
    monkeypatch.setattr(control._def, "HARDWARE_TRIGGER_MODE", control._def.HardwareTriggerMode.LEVEL)
    monkeypatch.setattr(control._def, "HARDWARE_TRIGGER_GLOBAL_RESET", True)
    monkeypatch.setattr(control._def, "ACQUISITION_MAX_PENDING_MB", 8000)  # simulated frames are 26 MP
    monkeypatch.setattr(control.sequencer_sim, "SPEED_UP_FACTOR", 50.0)


@pytest.fixture
def simulated_emission_wheel(monkeypatch):
    """One emission filter wheel, simulated, as USE_EMISSION_FILTER_WHEEL gives a machine (homed to 1)."""
    config = FilterWheelConfig(controller_type=FilterWheelControllerVariant.SQUID, indices=[1])
    monkeypatch.setattr(squid.config, "get_filter_wheel_config", lambda: config)


def saved_files(mpc) -> list:
    """Every data file the acquisition wrote, relative to its experiment folder, sorted.

    The per-acquisition warning log is left out: it comes into being with the first warning the run
    happens to log (a job-runner warm-up, the sequencer upload's probe), so whether it exists when the
    folder is listed depends on timing, not on what the acquisition produced.
    """
    root = os.path.join(mpc.base_path, mpc.experiment_ID)
    found = []
    for directory, _, names in os.walk(root):
        found.extend(
            os.path.relpath(os.path.join(directory, name), root) for name in names if not name.endswith(".log")
        )
    return sorted(found)


def coordinates_table(tracker, time_point: int = 0) -> pd.DataFrame:
    """The coordinates.csv the acquisition wrote for one time point: a row per FOV and z level."""
    folder = f"{time_point:0{multi_point_worker.FILE_ID_PADDING}}"
    return pd.read_csv(os.path.join(tracker.root, folder, "coordinates.csv"))


def run_acquisition(
    channels,
    *,
    sequenced: bool,
    monkeypatch,
    n_regions=1,
    nz=NZ,
    nt=1,
    binning=None,
    z_stacking_config=None,
    z_stack_order=None,
    filter_positions=None,
    exposures_ms=None,
    contrast_af=False,
    on_controller=None,
    piezo: bool = True,
    stepper: bool = False,
    dz_um: float = DZ_UM,
):
    """Run one acquisition in simulation; returns (tracker, sequencer status, piezo position or None without a piezo).

    stepper=True: a system without a piezo, whose stack runs on the simulated controller's Z stepper (a bare
    CephlaStage); the third value is then the raw Z counter at the end of the run."""
    piezo = piezo and not stepper
    monkeypatch.setattr(control._def, "USE_HARDWARE_SEQUENCED_ACQUISITION", sequenced)
    scope = control.microscope.Microscope.build_from_global_config(True)
    try:
        mcu = scope.low_level_drivers.microcontroller
        if piezo:
            scope.addons.piezo_stage = PiezoStage(
                mcu,
                {
                    "OBJECTIVE_PIEZO_HOME_UM": 20,
                    "OBJECTIVE_PIEZO_RANGE_UM": control._def.OBJECTIVE_PIEZO_RANGE_UM,
                    "OBJECTIVE_PIEZO_CONTROL_VOLTAGE_RANGE": 5,
                    "OBJECTIVE_PIEZO_FLIP_DIR": False,
                },
            )
            scope.addons.piezo_stage.home()
        else:
            scope.addons.piezo_stage = None  # a system without a piezo
        tracker = Tracker()
        mpc = ts.get_test_multi_point_controller(microscope=scope, callbacks=tracker.callbacks())
        mpc.liveController.set_trigger_mode(control._def.TriggerMode.HARDWARE)
        if binning is not None:
            scope.camera.set_binning(*binning)  # small frames: many FOVs stay fast
        for index in range(n_regions):
            mpc.scanCoordinates.add_single_fov_region(
                f"region_{index + 1}",
                center_x=mpc.stage.get_config().X_AXIS.MIN_POSITION + 1.0 + 0.5 * index,
                center_y=mpc.stage.get_config().Y_AXIS.MIN_POSITION + 1.0,
                center_z=mpc.stage.get_config().Z_AXIS.MIN_POSITION + 1.0,
            )
        mpc.set_selected_configurations(selected_configurations_name=channels)
        if filter_positions is not None:
            for config, position in zip(mpc.selected_configurations, filter_positions):
                config.filter_position = position
        if exposures_ms is not None:
            for config, exposure_ms in zip(mpc.selected_configurations, exposures_ms):
                config.exposure_time = exposure_ms
        mpc.set_af_flag(contrast_af)
        if on_controller is not None:
            on_controller(mpc)
        mpc.set_use_piezo(piezo)
        if stepper:
            # The simulated Z starts on its lower limit; a From Center stack reaches below its start.
            mpc.stage.move_z_to(mpc.stage.get_config().Z_AXIS.MIN_POSITION + 1.0)
        mpc.set_NZ(nz)
        mpc.set_deltaZ(dz_um)
        mpc.set_Nt(nt)
        if z_stacking_config is not None:
            mpc.z_stacking_config = z_stacking_config
        if z_stack_order is not None:
            mpc.set_z_stack_order(z_stack_order)
        mpc.run_acquisition()
        assert tracker.finished.wait(300), "acquisition did not finish"
        tracker.files = saved_files(mpc)
        tracker.root = os.path.join(mpc.base_path, mpc.experiment_ID)
        tracker.z_axis = mpc.stage.get_config().Z_AXIS
        if stepper:
            return tracker, mcu.seq_status, mcu.get_pos()[2]
        return tracker, mcu.seq_status, scope.addons.piezo_stage.position if piezo else None
    finally:
        scope.close()


def _capture_uploads(monkeypatch):
    """Every program the worker uploads, in order; the upload still reaches the controller."""
    from control.microcontroller import Microcontroller

    uploaded = []
    original_upload = Microcontroller.seq_upload
    monkeypatch.setattr(
        Microcontroller, "seq_upload", lambda self, program: (uploaded.append(program), original_upload(self, program))
    )
    return uploaded


def test_sequenced_and_software_sequenced_deliver_the_same_image_set(sequencing_setup, monkeypatch):
    software, software_status, _ = run_acquisition(FLUORESCENCE, sequenced=False, monkeypatch=monkeypatch)
    sequenced, status, piezo_um = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch)

    expected_order = [(z, name) for z in range(NZ) for name in FLUORESCENCE]
    assert [(z, name) for z, name, _, _ in software.images] == expected_order
    assert [(z, name, file_id) for z, name, file_id, _ in sequenced.images] == [
        (z, name, file_id) for z, name, file_id, _ in software.images
    ]
    # the piezo z recorded per image follows the stack, and the piezo is back where it started
    assert [z_um for _, _, _, z_um in sequenced.images] == pytest.approx(
        [20 + z * STEP_UM for z in range(NZ) for _ in FLUORESCENCE]
    )
    assert piezo_um == pytest.approx(20)

    # and it really was the controller that ran the stack
    assert status.state == SeqState.DONE and status.error == SeqError.NONE
    assert status.frames_fired == NZ * len(FLUORESCENCE)
    # ... and the software-sequenced run never spoke to the sequencer: the status field was never flagged.
    assert software_status is None


def test_the_illumination_lead_setting_reaches_the_controller(sequencing_setup, monkeypatch):
    uploaded = _capture_uploads(monkeypatch)
    monkeypatch.setattr(control._def, "SEQUENCER_ILLUMINATION_LEAD_US", 100)

    tracker, status, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch)

    assert status.frames_fired == NZ * len(FLUORESCENCE)
    [program] = uploaded
    assert [channel.illum_lead_us for channel in program.channels] == [100] * len(FLUORESCENCE)


def test_a_from_top_stack_steps_the_piezo_down_in_the_program_as_in_the_metadata(sequencing_setup, monkeypatch):
    """FROM TOP makes the stack step DOWN. The worker resolves that sign at the start of every time point,
    but the program is built once per acquisition, before any time point: built from the unresolved
    delta, it would step the piezo UP while every CaptureInfo says the next plane is below."""
    from control.core.sequenced_acquisition import piezo_step_lsb

    uploaded = _capture_uploads(monkeypatch)

    tracker, status, _ = run_acquisition(
        FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, z_stacking_config="FROM TOP"
    )

    assert status.frames_fired == NZ * len(FLUORESCENCE)
    [program] = uploaded
    assert program.loop.dz == piezo_step_lsb(-DZ_UM, control._def.OBJECTIVE_PIEZO_RANGE_UM, False)
    piezo_um = [z for _, _, _, z in tracker.images]  # z 0, 0, 1, 1, 2, 2
    assert piezo_um[len(FLUORESCENCE)] - piezo_um[0] == pytest.approx(-STEP_UM)  # the metadata steps down too


@pytest.mark.parametrize("order", ["CHANNEL FIRST", "Z FIRST"])
def test_a_from_center_stack_leaves_the_piezo_where_the_software_stack_does(sequencing_setup, monkeypatch, order):
    """After a From Center stack the controller leaves the piezo at the stack BOTTOM (of the last burst, in Z
    FIRST). The host must climb back to the centre, as the software stack does: the next FOV's From Center
    move starts from where the piezo was left, so left at the bottom every FOV would start half a stack
    below the previous one."""
    kwargs = dict(
        monkeypatch=monkeypatch, z_stacking_config="FROM CENTER", z_stack_order=order, n_regions=2, binning=(4, 4)
    )
    software, _, software_final_um = run_acquisition(FLUORESCENCE, sequenced=False, **kwargs)
    sequenced, _, sequenced_final_um = run_acquisition(FLUORESCENCE, sequenced=True, **kwargs)

    software_um = [z_um for _, _, _, z_um in software.images]
    assert sorted(software_um[: NZ * len(FLUORESCENCE)]) == pytest.approx([18.5, 18.5, 20.0, 20.0, 21.5, 21.5])
    # the same planes, each recorded where the controller put it: whole DAC counts above the stack bottom
    where_the_controller_put_them = [18.5 + round((um - 18.5) / DZ_UM) * STEP_UM for um in software_um]
    assert [z_um for _, _, _, z_um in sequenced.images] == pytest.approx(where_the_controller_put_them)
    assert sequenced_final_um == pytest.approx(software_final_um) == pytest.approx(20)


def test_an_ineligible_acquisition_falls_back_to_software_sequencing(sequencing_setup, monkeypatch):
    # An LED-matrix channel cannot be strobed from an MCU TTL port.
    channels = ["BF LED matrix full", "Fluorescence 488 nm Ex"]
    tracker, status, _ = run_acquisition(channels, sequenced=True, monkeypatch=monkeypatch)
    assert [(z, name) for z, name, _, _ in tracker.images] == [(z, name) for z in range(NZ) for name in channels]
    assert status.frames_fired == 0  # the controller's sequencer was never used


def test_a_z_first_acquisition_runs_one_single_channel_burst_per_channel(sequencing_setup, monkeypatch):
    """Hongquan, 2026-11-01: Z FIRST runs on the controller as one burst per channel, in channel order,
    and delivers the image set the software Z FIRST loop delivers, in its order."""
    runs = []
    uploads = []
    seq_run = control.microcontroller.Microcontroller.seq_run
    seq_upload = control.microcontroller.Microcontroller.seq_upload
    monkeypatch.setattr(
        control.microcontroller.Microcontroller,
        "seq_run",
        lambda self, start, channel=None: (runs.append((start, channel)), seq_run(self, start, channel))[1],
    )
    monkeypatch.setattr(
        control.microcontroller.Microcontroller,
        "seq_upload",
        lambda self, program: (uploads.append(program), seq_upload(self, program))[1],
    )

    software, software_status, _ = run_acquisition(
        FLUORESCENCE, sequenced=False, monkeypatch=monkeypatch, z_stack_order="Z FIRST"
    )
    sequenced, status, piezo_um = run_acquisition(
        FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, z_stack_order="Z FIRST"
    )

    expected_order = [(z, name) for name in FLUORESCENCE for z in range(NZ)]
    assert [(z, name) for z, name, _, _ in software.images] == expected_order
    assert [(z, name, file_id) for z, name, file_id, _ in sequenced.images] == [
        (z, name, file_id) for z, name, file_id, _ in software.images
    ]
    assert [z_um for _, _, _, z_um in sequenced.images] == pytest.approx(
        [20 + z * STEP_UM for _ in FLUORESCENCE for z in range(NZ)]
    )
    assert piezo_um == pytest.approx(20)  # the controller returned the piezo after the last burst
    # one burst per channel, each from the stack start, each selecting its channel of the ONE uploaded program
    assert [channel for _, channel in runs] == list(range(len(FLUORESCENCE)))
    assert len({start for start, _ in runs}) == 1
    assert [len(program.channels) for program in uploads] == [len(FLUORESCENCE)]
    assert status.state == SeqState.DONE and status.error == SeqError.NONE
    assert status.frames_fired == NZ  # the last burst's count
    assert software_status is None


def test_z_first_sets_each_channels_exposure_and_emission_filter_before_its_burst(
    sequencing_setup, simulated_emission_wheel, monkeypatch
):
    """Channels needing different filter positions fall back in CHANNEL FIRST; in Z FIRST the host
    moves the wheel, and sets the camera, for each channel before its burst."""
    scopes = []
    at_run = []  # (camera exposure, wheel position) when each burst starts
    seq_run = control.microcontroller.Microcontroller.seq_run

    def record_then_run(self, stack_start, channel=None):
        scope = scopes[0]
        at_run.append(
            (scope.camera.get_exposure_time(), scope.addons.emission_filter_wheel.get_filter_wheel_position()[1])
        )
        return seq_run(self, stack_start, channel)

    monkeypatch.setattr(control.microcontroller.Microcontroller, "seq_run", record_then_run)

    tracker, status, _ = run_acquisition(
        FLUORESCENCE,
        sequenced=True,
        monkeypatch=monkeypatch,
        z_stack_order="Z FIRST",
        filter_positions=[2, 3],
        exposures_ms=[5.0, 20.0],
        on_controller=lambda mpc: scopes.append(mpc.microscope),
    )

    assert [wheel for _, wheel in at_run] == [2, 3]
    assert [exposure for exposure, _ in at_run] == pytest.approx([5.0, 20.0])
    assert [(z, name) for z, name, _, _ in tracker.images] == [(z, name) for name in FLUORESCENCE for z in range(NZ)]
    assert status.frames_fired == NZ  # it was sequenced: the controller ran the last channel's burst


def test_one_plane_set_to_z_first_is_one_burst_of_every_channel(sequencing_setup, monkeypatch):
    """Z FIRST is an order of a stack's planes. One plane has no such order: the software path takes it channel by
    channel whatever the setting says, and the sequenced path follows - one burst of every channel, not one
    single-frame burst (with its set-up, and a laser AF re-anchor when asked for) per channel."""
    runs = []
    seq_run = control.microcontroller.Microcontroller.seq_run
    monkeypatch.setattr(
        control.microcontroller.Microcontroller,
        "seq_run",
        lambda self, start, channel=None: (runs.append(channel), seq_run(self, start, channel))[1],
    )

    software, _, _ = run_acquisition(
        FLUORESCENCE, sequenced=False, monkeypatch=monkeypatch, nz=1, z_stack_order="Z FIRST"
    )
    sequenced, status, _ = run_acquisition(
        FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, nz=1, z_stack_order="Z FIRST"
    )

    assert runs == [None], "one run of the whole program"
    assert status.frames_fired == len(FLUORESCENCE)
    assert [(z, name, file_id) for z, name, file_id, _ in sequenced.images] == [
        (z, name, file_id) for z, name, file_id, _ in software.images
    ]


def test_one_plane_set_to_z_first_with_differing_filters_runs_software_sequenced(
    sequencing_setup, simulated_emission_wheel, monkeypatch
):
    """With the order that is in effect at one plane (channel by channel), channels on different emission filters
    cannot share the burst: the run is software-sequenced, as it is when CHANNEL FIRST is selected."""
    reasons = []
    decide = multi_point_worker.ineligibility_reason

    def record(**kwargs):
        reasons.append(decide(**kwargs))
        return reasons[-1]

    monkeypatch.setattr(multi_point_worker, "ineligibility_reason", record)

    tracker, status, _ = run_acquisition(
        FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, nz=1, z_stack_order="Z FIRST", filter_positions=[2, 3]
    )

    assert len(reasons) == 1 and "2 emission filter positions" in reasons[0]
    assert [(z, name) for z, name, _, _ in tracker.images] == [(0, name) for name in FLUORESCENCE]
    assert status.frames_fired == 0  # the controller's sequencer was never used


def test_channels_needing_different_emission_filters_run_software_sequenced(
    sequencing_setup, simulated_emission_wheel, monkeypatch
):
    """The software path moves the emission filter wheel at every channel switch; a burst cannot."""
    reasons = []
    decide = multi_point_worker.ineligibility_reason

    def record(**kwargs):
        reasons.append(decide(**kwargs))
        return reasons[-1]

    monkeypatch.setattr(multi_point_worker, "ineligibility_reason", record)

    tracker, status, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, filter_positions=[2, 3])

    assert len(reasons) == 1 and "2 emission filter positions" in reasons[0] and "emission filter wheel" in reasons[0]
    assert [(z, name) for z, name, _, _ in tracker.images] == [(z, name) for z in range(NZ) for name in FLUORESCENCE]
    assert status.frames_fired == 0  # the controller's sequencer was never used


def test_the_emission_filter_position_the_channels_share_is_set_before_the_burst(
    sequencing_setup, simulated_emission_wheel, monkeypatch
):
    """The sequenced path never selects a channel, so nothing else would move the wheel there."""
    scopes = []
    wheel_at_run = []
    seq_run = control.microcontroller.Microcontroller.seq_run

    def record_then_run(self, stack_start, channel=None):
        wheel_at_run.append(scopes[0].addons.emission_filter_wheel.get_filter_wheel_position()[1])
        return seq_run(self, stack_start, channel)

    monkeypatch.setattr(control.microcontroller.Microcontroller, "seq_run", record_then_run)

    tracker, status, _ = run_acquisition(
        FLUORESCENCE,
        sequenced=True,
        monkeypatch=monkeypatch,
        n_regions=2,
        filter_positions=[3, 3],
        on_controller=lambda mpc: scopes.append(mpc.microscope),
    )

    assert status.frames_fired == NZ * len(FLUORESCENCE)  # the last run's count
    assert wheel_at_run == [3, 3]  # homed to 1; the burst setup moved it


def test_contrast_autofocus_does_not_leave_its_channel_settings_on_the_burst(
    sequencing_setup, simulated_emission_wheel, monkeypatch
):
    """Contrast autofocus selects its own channel per FOV: camera exposure, gain and filter position.
    The burst runs with the longest channel exposure and the shared filter position, so both are set
    up again after it."""
    scopes = []
    at_run = []  # (camera exposure, wheel position) when each burst starts
    moves = []
    seq_run = control.microcontroller.Microcontroller.seq_run
    move = squid.filter_wheel_controller.utils.SimulatedFilterWheelController.set_filter_wheel_position

    def record_then_run(self, stack_start, channel=None):
        scope = scopes[0]
        at_run.append(
            (scope.camera.get_exposure_time(), scope.addons.emission_filter_wheel.get_filter_wheel_position()[1])
        )
        return seq_run(self, stack_start, channel)

    def record_move(self, positions):
        moves.append(dict(positions))
        return move(self, positions)

    monkeypatch.setattr(control.microcontroller.Microcontroller, "seq_run", record_then_run)
    monkeypatch.setattr(
        squid.filter_wheel_controller.utils.SimulatedFilterWheelController, "set_filter_wheel_position", record_move
    )

    # The worker looks the autofocus channel up by name (a fresh merged object each time), so its
    # settings are given on the way out.
    get_channel = control.core.live_controller.LiveController.get_channel_by_name

    def af_channel_with_its_own_settings(self, objective, name):
        channel = get_channel(self, objective, name)
        if name == control._def.MULTIPOINT_AUTOFOCUS_CHANNEL:
            channel.filter_position = 5
            channel.exposure_time = 5.0
        return channel

    monkeypatch.setattr(
        control.core.live_controller.LiveController, "get_channel_by_name", af_channel_with_its_own_settings
    )

    tracker, status, _ = run_acquisition(
        FLUORESCENCE,
        sequenced=True,
        monkeypatch=monkeypatch,
        nz=1,
        n_regions=2,
        filter_positions=[3, 3],
        exposures_ms=[20.0, 50.0],
        contrast_af=True,
        on_controller=lambda mpc: scopes.append(mpc.microscope),
    )

    assert {1: 5} in moves  # autofocus did select its channel
    assert status.frames_fired == len(FLUORESCENCE)  # the last run's count
    assert at_run == [(50.0, 3), (50.0, 3)]


def test_differing_channel_gains_do_not_matter_on_a_camera_without_analog_gain(sequencing_setup, monkeypatch):
    """The ORCA-Fusion BT has no analog gain (its driver raises NotImplementedError); the gain values
    in its channel configs mean nothing, so they must not push the acquisition to software sequencing."""

    def no_gain(*args, **kwargs):
        raise NotImplementedError("Analog gain is not implemented for this camera.")

    real_run = multi_point_worker.MultiPointWorker.run

    def run_with_differing_gains(worker):
        # After construction (the simulated camera sets its own gain while it is built).
        for method in ("set_analog_gain", "get_analog_gain", "get_gain_range"):
            setattr(worker.camera, method, no_gain)
        for index, config in enumerate(worker.selected_configurations):
            config.analog_gain = 5.0 + index
        return real_run(worker)

    monkeypatch.setattr(multi_point_worker.MultiPointWorker, "run", run_with_differing_gains)

    tracker, status, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch)

    assert status.frames_fired == NZ * len(FLUORESCENCE)  # it WAS sequenced
    assert [(z, name) for z, name, _, _ in tracker.images] == [(z, name) for z in range(NZ) for name in FLUORESCENCE]


def test_failed_bursts_are_discarded_and_the_fov_retried_until_the_third_attempt(sequencing_setup, monkeypatch):
    real = multi_point_worker.burst_failure_reason
    calls = []

    def fail_twice(*args, **kwargs):
        calls.append(1)
        return "injected: a frame was dropped inside the burst" if len(calls) <= 2 else real(*args, **kwargs)

    monkeypatch.setattr(multi_point_worker, "burst_failure_reason", fail_twice)
    tracker, status, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch)

    assert len(calls) == 3  # retry, then retry again (Hongquan, 2026-09-20)
    # the two discarded bursts reached nobody: every image exactly once, in order
    assert [(z, name) for z, name, _, _ in tracker.images] == [(z, name) for z in range(NZ) for name in FLUORESCENCE]
    assert status.frames_fired == NZ * len(FLUORESCENCE)
    assert tracker.interventions == []


def test_a_third_failure_stops_the_acquisition_and_asks_the_user_to_intervene(sequencing_setup, monkeypatch):
    calls = []

    def always_fail(*args, **kwargs):
        calls.append(1)
        return "injected: the camera delivered only 5 of 6 frames"

    monkeypatch.setattr(multi_point_worker, "burst_failure_reason", always_fail)
    tracker, _, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch)

    assert len(calls) == 3  # three attempts, then stop
    assert tracker.images == []  # nothing of a failed burst is ever dispatched
    assert len(tracker.interventions) == 1  # the user is asked exactly once
    message = tracker.interventions[0]
    assert "region_1" in message and "3 times" in message
    assert "the camera delivered only 5 of 6 frames" in message
    assert "restart the acquisition" in message


def test_a_run_the_controller_refuses_fails_at_once_not_after_the_frame_timeout(sequencing_setup, monkeypatch):
    """First bench contact (2026-09-20): the laser interlock was open, the controller refused SEQ_RUN
    with INTERLOCK_OPEN and fired nothing - and the host then waited ~10 s per attempt for the "last
    expected frame" of a burst that had never started. What can still arrive is bounded by what the
    controller FIRED, not by what was expected."""
    import time

    def refuse(sequencer, stack_start, channel=None):
        sequencer._fail(SeqError.INTERLOCK_OPEN, 0)  # as the firmware does: Failed, nothing triggered

    monkeypatch.setattr(control.sequencer_sim.SimulatedSequencer, "_seq_run", refuse)

    started = time.time()
    tracker, status, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch)
    elapsed = time.time() - started

    assert tracker.images == []
    assert len(tracker.interventions) == 1 and "INTERLOCK_OPEN" in tracker.interventions[0]
    assert status.frames_fired == 0
    # Three attempts. With the dead wait that is 3 x ~10 s on top of building the microscope.
    assert (
        elapsed < 20
    ), f"three refused attempts took {elapsed:.0f} s: the burst waited for frames that were never fired"


def test_the_next_burst_starts_while_the_previous_one_is_still_being_handed_to_the_save_jobs(
    sequencing_setup, monkeypatch
):
    """Bench 2026-09-20: 0.36 s of every sequenced FOV was the worker blocked on the save queue
    before it moved the stage. A validated burst is now handed over on its own thread; the worker
    moves on. Order must survive a slow disk."""
    import time

    import control.microcontroller

    events = []  # (kind, region, time)
    real_dispatch = multi_point_worker.MultiPointWorker._dispatch_frame
    real_seq_run = control.microcontroller.Microcontroller.seq_run

    def slow_dispatch(worker, camera_frame, info):
        time.sleep(0.05)  # a slow disk: 6 frames = 0.3 s per burst, far longer than a simulated burst
        events.append(("dispatched", info.region_id, time.time()))
        return real_dispatch(worker, camera_frame, info)

    def seq_run(mcu, stack_start, channel=None):
        events.append(("burst", None, time.time()))
        return real_seq_run(mcu, stack_start, channel)

    monkeypatch.setattr(multi_point_worker.MultiPointWorker, "_dispatch_frame", slow_dispatch)
    monkeypatch.setattr(control.microcontroller.Microcontroller, "seq_run", seq_run)

    tracker, status, _ = run_acquisition(
        FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, n_regions=3, binning=(4, 4)
    )

    bursts = [t for kind, _, t in events if kind == "burst"]
    assert len(bursts) == 3
    first_region_done = max(t for kind, region, t in events if kind == "dispatched" and region == "region_1")
    assert bursts[1] < first_region_done, "the second burst waited for the first one's frames to be handed over"
    # ...and nothing was reordered or lost by doing so
    assert [(region, z, name) for _, region, _, z, name in tracker.full] == [
        (f"region_{r}", z, name) for r in (1, 2, 3) for z in range(NZ) for name in FLUORESCENCE
    ]
    assert tracker.interventions == []


def test_a_user_abort_still_saves_every_burst_that_was_already_validated(sequencing_setup, monkeypatch):
    """A validated burst is good data. Aborting while it is being handed to the save jobs must not
    drop the rest of it - software mode saves the frames it captured before an abort, too."""
    import time

    real_dispatch = multi_point_worker.MultiPointWorker._dispatch_frame
    dispatched = []

    def slow_dispatch_that_aborts_on_the_first_frame(worker, camera_frame, info):
        if not dispatched:
            worker.request_abort_fn()  # the user presses Abort while region_1 is being handed over
        time.sleep(0.05)
        dispatched.append((info.region_id, info.z_index, info.configuration.name))
        return real_dispatch(worker, camera_frame, info)

    monkeypatch.setattr(
        multi_point_worker.MultiPointWorker, "_dispatch_frame", slow_dispatch_that_aborts_on_the_first_frame
    )

    tracker, _, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, n_regions=4, binning=(4, 4))

    whole_burst = [("region_1", z, name) for z in range(NZ) for name in FLUORESCENCE]
    assert dispatched[: len(whole_burst)] == whole_burst  # all six frames, not just the first
    assert {region for region, _, _ in dispatched} < {"region_1", "region_2", "region_3", "region_4"}  # it DID abort
    # whatever was validated before the abort took effect is complete, never a partial burst
    assert len(dispatched) % len(whole_burst) == 0


def test_a_time_point_is_completely_handed_over_before_the_next_one_begins(sequencing_setup, monkeypatch):
    """Bursts overlap across FOVs, not across time points: a time point's image count, coordinates
    file and stats are written when it ends, so every one of its frames must have been handed over."""
    import time

    import control.microcontroller

    events = []
    real_dispatch = multi_point_worker.MultiPointWorker._dispatch_frame
    real_seq_run = control.microcontroller.Microcontroller.seq_run

    def slow_dispatch(worker, camera_frame, info):
        time.sleep(0.05)
        events.append(("dispatched", info.time_point, time.time()))
        return real_dispatch(worker, camera_frame, info)

    def seq_run(mcu, stack_start, channel=None):
        events.append(("burst", None, time.time()))
        return real_seq_run(mcu, stack_start, channel)

    monkeypatch.setattr(multi_point_worker.MultiPointWorker, "_dispatch_frame", slow_dispatch)
    monkeypatch.setattr(control.microcontroller.Microcontroller, "seq_run", seq_run)

    run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, n_regions=2, nt=2, binning=(4, 4))

    bursts = [t for kind, _, t in events if kind == "burst"]
    assert len(bursts) == 4  # 2 regions x 2 time points
    last_of_first_time_point = max(t for kind, time_point, t in events if kind == "dispatched" and time_point == 0)
    assert bursts[2] > last_of_first_time_point, "time point 1 began while time point 0 was still being handed over"


def test_the_qt_controller_forwards_the_intervention_message_to_the_gui_signal(qtbot):
    """The worker runs on its own thread; the GUI hears about an intervention through a Qt signal."""
    import tests.control.gui_test_stubs as gts

    scope = control.microscope.Microscope.build_from_global_config(True)
    try:
        mpc = gts.get_test_qt_multi_point_controller(microscope=scope)
        with qtbot.waitSignal(mpc.user_intervention_needed, timeout=2000) as blocker:
            mpc.callbacks.signal_user_intervention_needed("check the camera cable")
        assert blocker.args == ["check the camera cable"]
    finally:
        scope.close()


def test_many_positions_and_time_points_pair_every_frame_and_write_the_same_files(sequencing_setup, monkeypatch):
    """The stress case: many bursts back to back, across time points, with the camera thread and
    the worker thread running concurrently. Every frame must land on its own (time point, region,
    fov, z, channel), and the files on disk must be the ones a software-sequenced run writes."""
    channels = ["Fluorescence 405 nm Ex", "Fluorescence 488 nm Ex", "Fluorescence 561 nm Ex"]
    kwargs = dict(monkeypatch=monkeypatch, n_regions=6, nz=4, nt=2, binning=(4, 4))
    software, _, _ = run_acquisition(channels, sequenced=False, **kwargs)
    sequenced, status, piezo_um = run_acquisition(channels, sequenced=True, **kwargs)

    assert len(software.full) == 6 * 4 * 3 * 2
    assert sequenced.full == software.full  # same images, same order, same identities
    assert len(set(sequenced.full)) == len(sequenced.full)  # nothing delivered twice
    assert sequenced.interventions == []
    assert status.state == SeqState.DONE and status.frames_fired == 4 * 3  # the last FOV's burst
    assert piezo_um == pytest.approx(20)

    assert len(software.files) > 0
    assert sequenced.files == software.files


def test_a_single_plane_acquisition_without_a_piezo_runs_one_flat_burst_per_fov(sequencing_setup, monkeypatch):
    software, software_status, _ = run_acquisition(
        FLUORESCENCE, sequenced=False, monkeypatch=monkeypatch, nz=1, n_regions=2, piezo=False
    )
    uploaded = _capture_uploads(monkeypatch)
    sequenced, status, piezo_um = run_acquisition(
        FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, nz=1, n_regions=2, piezo=False
    )

    [program] = uploaded
    assert program.loop.stack_axis_type == StackAxisType.NONE
    assert (program.loop.n_layers, program.loop.dz, program.loop.return_to_start) == (1, 0, False)
    assert program.loop.z_settle_us == 0  # nothing can have moved before the burst: no wait
    assert status.state == SeqState.DONE and status.error == SeqError.NONE
    assert status.frames_fired == len(FLUORESCENCE)  # the last FOV's burst
    assert len(sequenced.images) == 2 * len(FLUORESCENCE)
    assert [z_um for _, _, _, z_um in sequenced.images] == [None] * (2 * len(FLUORESCENCE))
    assert [(z, name, file_id) for z, name, file_id, _ in sequenced.images] == [
        (z, name, file_id) for z, name, file_id, _ in software.images
    ]
    assert sequenced.files == software.files
    assert piezo_um is None and software_status is None
    table = coordinates_table(sequenced)
    assert "z_piezo (um)" not in table.columns  # no piezo on the system: no piezo column (design 6.3)
    assert list(table.columns) == list(coordinates_table(software).columns) and len(table) == 2


def test_a_single_plane_acquisition_on_a_piezo_system_is_flat_and_keeps_the_piezo_metadata(
    sequencing_setup, monkeypatch
):
    uploaded = _capture_uploads(monkeypatch)
    tracker, status, piezo_um = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, nz=1)

    [program] = uploaded
    assert program.loop.stack_axis_type == StackAxisType.NONE
    # no settle in the program: it moves nothing, and the worker settles the piezo after its own laser-AF move
    assert program.loop.z_settle_us == 0
    assert status.state == SeqState.DONE and status.frames_fired == len(FLUORESCENCE)
    assert [z_um for _, _, _, z_um in tracker.images] == pytest.approx([20.0] * len(FLUORESCENCE))  # the piezo's home
    assert piezo_um == pytest.approx(20.0)  # the host's piezo record is untouched by a flat run
    assert list(coordinates_table(tracker)["z_piezo (um)"]) == pytest.approx([20.0])  # one FOV, one plane


def test_a_single_plane_acquisition_with_z_first_selected_runs_one_burst_of_every_channel(
    sequencing_setup, monkeypatch
):
    """One plane has no stack order: with Z FIRST left selected a FOV is still ONE burst of every channel of the
    flat program (no channel selected), as the software path takes one plane channel by channel. It delivers the
    software run's image set; no stack start, piezo untouched."""
    runs = []
    seq_run = control.microcontroller.Microcontroller.seq_run
    monkeypatch.setattr(
        control.microcontroller.Microcontroller,
        "seq_run",
        lambda self, start, channel=None: (runs.append((start, channel)), seq_run(self, start, channel))[1],
    )
    uploaded = _capture_uploads(monkeypatch)
    software, _, _ = run_acquisition(
        FLUORESCENCE, sequenced=False, monkeypatch=monkeypatch, nz=1, z_stack_order="Z FIRST"
    )
    sequenced, status, piezo_um = run_acquisition(
        FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, nz=1, z_stack_order="Z FIRST"
    )

    [program] = uploaded
    assert program.loop.stack_axis_type == StackAxisType.NONE and len(program.channels) == len(FLUORESCENCE)
    assert [(z, name, file_id) for z, name, file_id, _ in sequenced.images] == [
        (z, name, file_id) for z, name, file_id, _ in software.images
    ]
    assert runs == [(0, None)]  # one burst of the whole program: no channel selected, no stack start
    assert status.state == SeqState.DONE and status.frames_fired == len(FLUORESCENCE)
    assert piezo_um == pytest.approx(20.0)  # the piezo's home: untouched by a flat run


# --- z-stacks on the controller's Z stepper (a system without a piezo) ----------------------------------

STEPPER = dict(stepper=True, binning=(4, 4))
IMAGE_SUFFIXES = (".tiff", ".tif", ".bmp")


def _record_stepper_runs(monkeypatch):
    """(the Z counter when SEQ_RUN is sent, its stack start, its channel) for every burst; the run still happens."""
    runs = []
    seq_run = control.microcontroller.Microcontroller.seq_run

    def record_then_run(self, stack_start, channel=None):
        runs.append((self.get_pos()[2], stack_start, channel))
        return seq_run(self, stack_start, channel)

    monkeypatch.setattr(control.microcontroller.Microcontroller, "seq_run", record_then_run)
    return runs


def _record_z_moves(monkeypatch):
    """Every Z move the host sends to the stage, in order: ("move_z", rel_mm) / ("move_z_to", abs_mm)."""
    moves = []
    for name in ("move_z", "move_z_to"):
        real = getattr(squid.stage.cephla.CephlaStage, name)

        def recorded(self, mm, blocking=True, _name=name, _real=real):
            moves.append((_name, mm))
            return _real(self, mm, blocking)

        monkeypatch.setattr(squid.stage.cephla.CephlaStage, name, recorded)
    return moves


def _record_eligibility(monkeypatch):
    """Every answer of the eligibility check (None: the acquisition is hardware-sequenced)."""
    reasons = []
    real = multi_point_worker.ineligibility_reason

    def recorded(**kwargs):
        reasons.append(real(**kwargs))
        return reasons[-1]

    monkeypatch.setattr(multi_point_worker, "ineligibility_reason", recorded)
    return reasons


def _usteps(tracker, um: float) -> int:
    return tracker.z_axis.convert_real_units_to_ustep(um / 1000)


@pytest.mark.parametrize("config", ["FROM BOTTOM", "FROM CENTER"])
def test_a_stepper_stack_delivers_the_same_image_set_as_the_software_run(sequencing_setup, monkeypatch, config):
    # The stepper's own settle, told apart from the piezo's delay (20 ms by default, as this one).
    monkeypatch.setattr(control._def, "SCAN_STABILIZATION_TIME_MS_Z", 35)
    monkeypatch.setattr(control._def, "MULTIPOINT_PIEZO_DELAY_MS", 20)
    kwargs = dict(monkeypatch=monkeypatch, z_stacking_config=config, n_regions=2, **STEPPER)
    software, software_status, software_z = run_acquisition(FLUORESCENCE, sequenced=False, **kwargs)
    uploaded = _capture_uploads(monkeypatch)
    sequenced, status, sequenced_z = run_acquisition(FLUORESCENCE, sequenced=True, **kwargs)

    # It was the controller that stepped Z ...
    assert software_status is None
    assert status.state == SeqState.DONE and status.error == SeqError.NONE
    assert status.frames_fired == NZ * len(FLUORESCENCE)
    [program] = uploaded
    loop = program.loop
    assert (loop.stack_axis_type, loop.stack_axis_id) == (StackAxisType.STEPPER, control._def.AXIS.Z)
    assert (loop.dz, loop.return_to_start) == (_usteps(sequenced, DZ_UM), False)
    assert loop.z_settle_us == 35_000
    # ... and it delivered what the software run delivers: the same images, in the same order, each plane at the
    # same stage Z, in the same files.
    assert sequenced.full == software.full
    assert [info.file_id for info in sequenced.infos] == [info.file_id for info in software.infos]
    assert [info.position.z_mm for info in sequenced.infos] == pytest.approx(
        [info.position.z_mm for info in software.infos], abs=1e-9
    )
    assert all(info.z_piezo_um is None for info in sequenced.infos)
    assert sequenced.files == software.files
    assert sequenced_z == software_z  # and the run ends where the software run ends


def test_between_fovs_the_stage_rests_on_the_stack_bottom_and_goes_up_to_the_reference_at_the_end(
    sequencing_setup, monkeypatch
):
    runs = _record_stepper_runs(monkeypatch)
    moves = _record_z_moves(monkeypatch)

    tracker, status, _ = run_acquisition(
        FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, z_stacking_config="FROM CENTER", n_regions=3, **STEPPER
    )

    assert len(runs) == 3 and len(tracker.images) == 3 * NZ * len(FLUORESCENCE)
    assert all(counter == stack_start for counter, stack_start, _ in runs)  # each burst starts where the stage rests
    assert len({stack_start for _, stack_start, _ in runs}) == 1  # to the microstep: the same bottom for every FOV
    assert [name for name, _ in moves].count("move_z") == 1  # one preparation for the three FOVs
    # The end: the return after the last burst, then up to the reference (half a stack: one step for NZ = 3),
    # then the controller's move to the start position, as after every acquisition.
    assert [name for name, _ in moves[-3:]] == ["move_z_to"] * 3
    bottom_mm, reference_mm, start_mm = (mm for _, mm in moves[-3:])
    assert reference_mm == pytest.approx(bottom_mm + DZ_UM / 1000)
    assert start_mm == pytest.approx(reference_mm)


def test_three_regions_and_two_time_points_do_not_drift(sequencing_setup, monkeypatch):
    runs = _record_stepper_runs(monkeypatch)

    tracker, status, _ = run_acquisition(
        FLUORESCENCE,
        sequenced=True,
        monkeypatch=monkeypatch,
        z_stacking_config="FROM CENTER",
        n_regions=3,
        nt=2,
        **STEPPER,
    )

    assert len(runs) == 6 and len(tracker.images) == 6 * NZ * len(FLUORESCENCE)
    assert all(counter == stack_start for counter, stack_start, _ in runs)
    assert len({stack_start for _, stack_start, _ in runs}) == 1  # every stack of both time points on one bottom


def test_with_autofocus_between_fovs_the_stack_is_prepared_again(sequencing_setup, monkeypatch):
    """Something moved Z since the return: the reference is the new focus, and the preparation runs from it.

    The autofocus is one with a reach, as the real one (it scans a few um around where it starts): it finds the
    focus only within 2 um of its start, and ends on the edge of its search otherwise. The stack's half height
    is 3 um, so started from the stack bottom it would lose the focus; it starts from the focus of the FOV
    before."""
    from control.core.auto_focus_controller import AutoFocusController

    monkeypatch.setattr(control._def.Acquisition, "NUMBER_OF_FOVS_PER_AF", 1)
    focus_mm = []
    REACH_MM = 0.002

    def autofocus(self, focus_map_override=False):
        # The sample's focus is 1.5 um higher at every FOV.
        started_mm = self.stage.get_pos().z_mm
        focus_mm.append(started_mm if not focus_mm else focus_mm[-1] + 0.0015)
        found_mm = min(max(focus_mm[-1], started_mm - REACH_MM), started_mm + REACH_MM)
        self.stage.move_z_to(found_mm)

    monkeypatch.setattr(AutoFocusController, "autofocus", autofocus)
    runs = _record_stepper_runs(monkeypatch)
    moves = _record_z_moves(monkeypatch)

    tracker, status, _ = run_acquisition(
        FLUORESCENCE,
        sequenced=True,
        monkeypatch=monkeypatch,
        z_stacking_config="FROM CENTER",
        n_regions=3,
        contrast_af=True,
        **STEPPER,
    )

    assert len(focus_mm) == 3 and len(runs) == 3
    starts = [stack_start for _, stack_start, _ in runs]
    assert [b - a for a, b in zip(starts, starts[1:])] == [_usteps(tracker, 1.5)] * 2  # the stack follows the focus
    assert all(counter == stack_start for counter, stack_start, _ in runs)
    assert [name for name, _ in moves].count("move_z") == 3  # prepared again at every FOV


def test_a_failed_stepper_burst_is_back_on_the_bottom_before_the_retry(sequencing_setup, monkeypatch):
    real = multi_point_worker.burst_failure_reason
    calls = []

    def fail_once(*args, **kwargs):
        calls.append(1)
        return "injected: a frame was dropped inside the burst" if len(calls) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(multi_point_worker, "burst_failure_reason", fail_once)
    runs = _record_stepper_runs(monkeypatch)

    tracker, status, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, **STEPPER)

    # The discarded burst left Z on its top plane; the retry starts on the bottom again, to the microstep.
    assert len(runs) == 2
    (_, first_start, _), (counter_at_retry, retry_start, _) = runs
    assert counter_at_retry == retry_start == first_start
    assert [(z, name) for z, name, _, _ in tracker.images] == [(z, name) for z in range(NZ) for name in FLUORESCENCE]
    assert tracker.interventions == []


def test_a_user_abort_during_a_stepper_burst_ends_where_the_software_run_ends(sequencing_setup, monkeypatch):
    kwargs = dict(monkeypatch=monkeypatch, z_stacking_config="FROM CENTER", n_regions=2, **STEPPER)
    _, _, software_z = run_acquisition(FLUORESCENCE, sequenced=False, **kwargs)
    wait = multi_point_worker.MultiPointWorker._wait_for_sequence

    def abort_then_wait(worker, timeout_s):
        worker.request_abort_fn()  # the user presses Abort while the controller runs the first burst
        return wait(worker, timeout_s)

    monkeypatch.setattr(multi_point_worker.MultiPointWorker, "_wait_for_sequence", abort_then_wait)
    runs = _record_stepper_runs(monkeypatch)
    moves = _record_z_moves(monkeypatch)

    tracker, status, final_z = run_acquisition(FLUORESCENCE, sequenced=True, **kwargs)

    assert len(runs) == 1 and tracker.interventions == []  # it did abort, and as a user abort
    # Up to the reference from the bottom, then the controller's move to the start position: Z is not left parked
    # half a stack low.
    assert [name for name, _ in moves[-2:]] == ["move_z_to"] * 2
    assert moves[-2][1] == pytest.approx(moves[-1][1])
    assert final_z == software_z


def test_a_stepper_run_that_ends_on_an_unexpected_error_is_brought_back_to_its_start_position(
    sequencing_setup, monkeypatch
):
    """An error out of the second FOV's stack (its frames cannot be handed over) ends the run with the stage on
    that stack's top plane. The worker moves nothing more; the acquisition's end brings the stage to its start
    position, as after every run, so Z is left neither in the stack nor on its bottom."""
    from control.core.burst_dispatcher import BurstDispatcher

    kwargs = dict(monkeypatch=monkeypatch, z_stacking_config="FROM CENTER", n_regions=2, **STEPPER)
    _, _, software_z = run_acquisition(FLUORESCENCE, sequenced=False, **kwargs)
    submit = BurstDispatcher.submit
    submitted = []

    def fail_at_the_second_fov(self, burst):
        submitted.append(1)
        if len(submitted) == 2:
            raise RuntimeError("injected: the frames cannot be handed over")
        return submit(self, burst)

    monkeypatch.setattr(BurstDispatcher, "submit", fail_at_the_second_fov)
    moves = _record_z_moves(monkeypatch)

    tracker, status, final_z = run_acquisition(FLUORESCENCE, sequenced=True, **kwargs)

    assert len(submitted) == 2 and len(tracker.images) == NZ * len(FLUORESCENCE)  # the first FOV's images only
    # After the preparation: the first FOV's return to the bottom, nothing from the worker after the error, then
    # the controller's move to the start position.
    names = [name for name, _ in moves]
    assert names[names.index("move_z") + 1 :] == ["move_z_to", "move_z_to"]
    bottom_mm, start_mm = moves[-2][1], moves[-1][1]
    assert start_mm == pytest.approx(bottom_mm + DZ_UM / 1000)  # half a stack above the bottom: one step for NZ = 3
    assert final_z == software_z


def test_z_first_on_a_stepper_runs_one_burst_per_channel_from_the_bottom(
    sequencing_setup, simulated_emission_wheel, monkeypatch
):
    scopes = []
    wheel_moves = []  # (the positions asked for, the Z counter then)
    move = squid.filter_wheel_controller.utils.SimulatedFilterWheelController.set_filter_wheel_position

    def record_move(self, positions):
        wheel_moves.append((dict(positions), scopes[0].low_level_drivers.microcontroller.get_pos()[2]))
        return move(self, positions)

    monkeypatch.setattr(
        squid.filter_wheel_controller.utils.SimulatedFilterWheelController, "set_filter_wheel_position", record_move
    )
    kwargs = dict(
        monkeypatch=monkeypatch,
        z_stack_order="Z FIRST",
        filter_positions=[2, 3],
        on_controller=lambda mpc: scopes.append(mpc.microscope),
        **STEPPER,
    )
    software, _, _ = run_acquisition(FLUORESCENCE, sequenced=False, **kwargs)
    del wheel_moves[:]
    runs = _record_stepper_runs(monkeypatch)

    sequenced, status, _ = run_acquisition(FLUORESCENCE, sequenced=True, **kwargs)

    assert [(z, name) for z, name, _, _ in sequenced.images] == [(z, name) for name in FLUORESCENCE for z in range(NZ)]
    assert sequenced.full == software.full
    assert [channel for _, _, channel in runs] == [0, 1]
    (_, bottom, _), _ = runs
    assert [(counter, stack_start) for counter, stack_start, _ in runs] == [(bottom, bottom)] * 2
    # The second channel's filter is moved with the stage back on the bottom (the first one's before the stack).
    assert ({1: 3}, bottom) in wheel_moves
    assert status.frames_fired == NZ


def test_a_stepper_stack_past_the_limit_is_refused_at_run_and_nothing_is_saved(sequencing_setup, monkeypatch):
    uploaded = _capture_uploads(monkeypatch)
    seq_run = control.microcontroller.Microcontroller.seq_run

    def narrow_the_limit_then_run(self, stack_start, channel=None):
        # Z's travel ends one microstep short of the top plane.
        dz = uploaded[-1].loop.dz
        top = stack_start + (NZ - 1) * dz
        if dz > 0:
            self._serial.z_pos_limit = top - 1
        else:
            self._serial.z_neg_limit = top + 1
        return seq_run(self, stack_start, channel)

    monkeypatch.setattr(control.microcontroller.Microcontroller, "seq_run", narrow_the_limit_then_run)
    moves = _record_z_moves(monkeypatch)

    tracker, status, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, **STEPPER)

    assert status.error == SeqError.STACK_OUT_OF_RANGE and status.frames_fired == 0
    assert len(tracker.interventions) == 1 and "STACK_OUT_OF_RANGE" in tracker.interventions[0]
    assert tracker.images == []
    assert [name for name in tracker.files if name.endswith(IMAGE_SUFFIXES)] == []
    assert [name for name, _ in moves].count("move_z") == 0  # From Bottom, and nothing ever left the bottom


def _software_fallback(tracker, status):
    assert status.frames_fired == 0  # the controller's sequencer never ran
    assert [(z, name) for z, name, _, _ in tracker.images] == [(z, name) for z in range(NZ) for name in FLUORESCENCE]


def test_a_stage_whose_z_is_not_the_controllers_falls_back_with_the_axis_reason(sequencing_setup, monkeypatch):
    """What a CombinedStage (PI focus stage) and a PriorStage answer (tests/squid): no controller Z axis."""
    monkeypatch.setattr(squid.stage.cephla.CephlaStage, "controller_z_axis", lambda self: None)
    reasons = _record_eligibility(monkeypatch)

    tracker, status, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, **STEPPER)

    assert reasons == ["the z-stack axis is not driven by the controller (PI focus stage / Prior stage)"]
    _software_fallback(tracker, status)


def test_a_z_axis_configured_for_encoder_position_falls_back_with_the_counter_reason(sequencing_setup, monkeypatch):
    def use_encoder(mpc):
        # USE_ENCODER_Z, with an encoder step equal to a microstep so the simulated axis still moves as before.
        z_axis = mpc.stage.get_config().Z_AXIS
        monkeypatch.setattr(
            z_axis, "ENCODER_STEP_SIZE", z_axis.SCREW_PITCH / (z_axis.MICROSTEPS_PER_STEP * z_axis.FULL_STEPS_PER_REV)
        )
        monkeypatch.setattr(z_axis, "ENCODER_SIGN", squid.config.DirectionSign.DIRECTION_SIGN_POSITIVE)
        monkeypatch.setattr(z_axis, "USE_ENCODER", True)

    reasons = _record_eligibility(monkeypatch)

    tracker, status, _ = run_acquisition(
        FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, on_controller=use_encoder, **STEPPER
    )

    assert len(reasons) == 1 and reasons[0].startswith("the Z axis is configured to report encoder position")
    _software_fallback(tracker, status)


def test_z_encoder_reporting_falls_back_with_the_counter_reason(sequencing_setup, monkeypatch):
    monkeypatch.setattr(control.microcontroller.Microcontroller, "z_reports_motor_counter", lambda self: False)
    reasons = _record_eligibility(monkeypatch)

    tracker, status, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, **STEPPER)

    assert len(reasons) == 1 and reasons[0].startswith("the controller is reporting the Z encoder as position")
    _software_fallback(tracker, status)


def test_a_stepper_stack_under_a_laser_autofocus_on_the_piezo_falls_back(sequencing_setup, monkeypatch):
    """A scope with a piezo whose stack steps the motor: its laser autofocus would correct on the piezo."""
    reasons = _record_eligibility(monkeypatch)
    monkeypatch.setattr(LaserAutofocusController, "move_to_target", lambda self, target_um: True)

    def laser_autofocus_on_a_piezo(mpc):
        laser_af = mpc.laserAutoFocusController
        laser_af.piezo = object()  # only asked about: the autofocus move itself is replaced above
        laser_af.laser_af_properties = laser_af.laser_af_properties.model_copy(update={"has_reference": True})
        mpc.set_reflection_af_flag(True)

    tracker, status, _ = run_acquisition(
        FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, on_controller=laser_autofocus_on_a_piezo, **STEPPER
    )

    assert reasons == [
        "laser autofocus corrects focus with the piezo while the stack steps the Z stepper: "
        "the stage would not follow the focus"
    ]
    _software_fallback(tracker, status)


def test_a_from_top_stepper_stack_falls_back(sequencing_setup, monkeypatch):
    reasons = _record_eligibility(monkeypatch)

    tracker, status, _ = run_acquisition(
        FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, z_stacking_config="FROM TOP", **STEPPER
    )

    assert reasons == ["a FROM TOP stepper stack steps downward; the sequencer cannot backlash-compensate it"]
    _software_fallback(tracker, status)


def test_a_negative_step_stepper_stack_falls_back(sequencing_setup, monkeypatch):
    reasons = _record_eligibility(monkeypatch)

    tracker, status, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, dz_um=-DZ_UM, **STEPPER)

    assert len(reasons) == 1 and reasons[0].startswith("the z step is negative (-1.5000 um)")
    _software_fallback(tracker, status)


# Metadata, with a step that does not divide into microsteps: 1.4 um is 14.93 microsteps of this Z axis
# (0.3 mm screw, 200 full steps, 16 microsteps: 0.09375 um), so the controller steps 15 = 1.40625 um.
REQUESTED_UM = 1.4
QUANTIZED_UM = 1.40625


def test_stepper_planes_and_the_coordinates_table_step_by_the_quantized_dz(sequencing_setup, monkeypatch):
    tracker, status, _ = run_acquisition(
        FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, dz_um=REQUESTED_UM, **STEPPER
    )

    assert status.frames_fired == NZ * len(FLUORESCENCE)  # it was sequenced
    z_um = [info.position.z_mm * 1000 for info in tracker.infos if info.configuration.name == FLUORESCENCE[0]]
    assert np.diff(z_um) == pytest.approx([QUANTIZED_UM] * (NZ - 1))
    assert all(info.z_piezo_um is None for info in tracker.infos)
    table = coordinates_table(tracker)
    assert np.diff(table["z (um)"]) == pytest.approx([QUANTIZED_UM] * (NZ - 1))
    assert "z_piezo (um)" not in table.columns


def test_the_ome_z_spacing_is_the_quantized_step_and_the_parameters_keep_the_request(sequencing_setup, monkeypatch):
    import tifffile

    monkeypatch.setattr(control._def, "FILE_SAVING_OPTION", control._def.FileSavingOption.OME_TIFF)

    def new_experiment_with_the_requested_step(mpc):
        # As the GUI does: the step is set before the experiment starts (the stub starts one when it is built).
        mpc.set_deltaZ(REQUESTED_UM)
        mpc.start_new_experiment("stepper z spacing")

    tracker, status, _ = run_acquisition(
        FLUORESCENCE,
        sequenced=True,
        monkeypatch=monkeypatch,
        dz_um=REQUESTED_UM,
        on_controller=new_experiment_with_the_requested_step,
        **STEPPER,
    )

    assert status.frames_fired == NZ * len(FLUORESCENCE)
    ome_files = [name for name in tracker.files if name.endswith(".ome.tiff")]
    assert ome_files
    for name in ome_files:
        with tifffile.TiffFile(os.path.join(tracker.root, name)) as tif:
            pixels = ET.fromstring(tif.ome_metadata).find(
                "ome:Image/ome:Pixels", {"ome": "http://www.openmicroscopy.org/Schemas/OME/2016-06"}
            )
        assert float(pixels.get("PhysicalSizeZ")) == pytest.approx(QUANTIZED_UM)
    with open(os.path.join(tracker.root, "acquisition parameters.json")) as f:
        assert json.load(f)["dz(um)"] == pytest.approx(REQUESTED_UM)


def test_the_zarr_z_scale_is_the_quantized_step(sequencing_setup, monkeypatch):
    monkeypatch.setattr(control._def, "FILE_SAVING_OPTION", control._def.FileSavingOption.ZARR_V3)
    # What every frame's saving job is handed, in this process, before it goes to the saving process.
    z_steps_handed_over = []
    dispatch = job_processing.JobRunner.dispatch

    def recorded_dispatch(self, job):
        dispatch(self, job)
        if isinstance(job, job_processing.SaveZarrJob):
            z_steps_handed_over.append(job.zarr_writer_info.z_step_um)

    monkeypatch.setattr(job_processing.JobRunner, "dispatch", recorded_dispatch)

    tracker, status, _ = run_acquisition(
        FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, dz_um=REQUESTED_UM, **STEPPER
    )

    assert status.frames_fired == NZ * len(FLUORESCENCE)
    assert len(z_steps_handed_over) == NZ * len(FLUORESCENCE)
    assert z_steps_handed_over == pytest.approx([QUANTIZED_UM] * len(z_steps_handed_over))
    if multiprocessing.get_start_method() == "fork":
        # The saving process is a fork of this one, and tensorstore aborts in a forked child once the parent
        # has used it (the Zarr writer's own tests, when they ran earlier in this process). What the files
        # say for a given z step is those tests' subject; here it is checked where the process is spawned.
        return
    z_scales = []
    for name in tracker.files:
        if os.path.basename(name) != "zarr.json":
            continue
        with open(os.path.join(tracker.root, name)) as f:
            ome = json.load(f).get("attributes", {}).get("ome", {})
        for multiscale in ome.get("multiscales", []):
            z_scales.append(multiscale["datasets"][0]["coordinateTransformations"][0]["scale"][2])  # t, c, z, y, x
    assert z_scales and z_scales == pytest.approx([QUANTIZED_UM] * len(z_scales))
