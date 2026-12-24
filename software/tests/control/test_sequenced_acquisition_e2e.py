"""End to end, in simulation: a hardware-sequenced acquisition must deliver exactly the image set a
software-sequenced one does - same count, same order, same z / channel / file ids - through the
real MultiPointWorker, the simulated controller's sequencer and the simulated camera."""

import os
import threading

import pandas as pd
import pytest

import control._def
import control.core.live_controller
import control.core.multi_point_worker as multi_point_worker
import control.microcontroller
import control.microscope
import control.sequencer_sim
import squid.config
import squid.filter_wheel_controller.utils
import tests.control.test_stubs as ts
from control.core.multi_point_utils import MultiPointControllerFunctions
from control.piezo import PiezoStage
from control.sequencer_program import SeqError, SeqState, StackAxisType
from squid.config import FilterWheelConfig, FilterWheelControllerVariant

FLUORESCENCE = ["Fluorescence 405 nm Ex", "Fluorescence 488 nm Ex"]
NZ = 3
DZ_UM = 1.5


class Tracker:
    def __init__(self):
        self.finished = threading.Event()
        self.images = []  # (z_index, channel name, file_id, z_piezo_um), in arrival order
        self.full = []  # (time_point, region, fov, z_index, channel name), in arrival order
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
):
    """Run one acquisition in simulation; returns (tracker, sequencer status, piezo position or None without a piezo)."""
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
        mpc.set_NZ(nz)
        mpc.set_deltaZ(DZ_UM)
        mpc.set_Nt(nt)
        if z_stacking_config is not None:
            mpc.z_stacking_config = z_stacking_config
        if z_stack_order is not None:
            mpc.set_z_stack_order(z_stack_order)
        mpc.run_acquisition()
        assert tracker.finished.wait(300), "acquisition did not finish"
        tracker.files = saved_files(mpc)
        tracker.root = os.path.join(mpc.base_path, mpc.experiment_ID)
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
        [20 + z * DZ_UM for z in range(NZ) for _ in FLUORESCENCE]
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
    assert piezo_um[len(FLUORESCENCE)] - piezo_um[0] == pytest.approx(-DZ_UM)  # the metadata steps down too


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
    assert [z_um for _, _, _, z_um in sequenced.images] == pytest.approx(software_um)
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
        [20 + z * DZ_UM for _ in FLUORESCENCE for z in range(NZ)]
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


def test_a_single_plane_z_first_acquisition_runs_one_burst_per_channel_of_one_flat_program(
    sequencing_setup, monkeypatch
):
    """At one plane the Z FIRST model holds: one burst per channel, each selecting its channel of the ONE flat
    program the controller holds, delivering the software Z FIRST run's image set; no stack start, piezo untouched."""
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
    assert [channel for _, channel in runs] == list(range(len(FLUORESCENCE)))  # one burst per channel, selecting it
    assert {start for start, _ in runs} == {0}  # a flat program: no stack start
    assert status.state == SeqState.DONE and status.frames_fired == 1  # the last burst: one channel, one plane
    assert piezo_um == pytest.approx(20.0)  # the piezo's home: untouched by a flat run
