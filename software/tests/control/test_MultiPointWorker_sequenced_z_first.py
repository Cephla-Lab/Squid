"""Hardware-sequenced Z FIRST: one single-channel burst per channel (Hongquan, 2026-11-01).

A bare MultiPointWorker (no __init__) whose burst runner is replaced by a recorder, so the loop
around the bursts is tested on its own: which bursts run, in what order, what the controller held
and what the camera and the emission filter were set to when each one ran.
"""

import threading
from unittest.mock import MagicMock

import squid.abc
from control.core.multi_point_worker import MultiPointWorker
from control.core.pending_captures import PendingCaptures
from control.core.sequenced_acquisition import (
    ChannelPlan,
    ControllerDidNotStop,
    StackPlan,
    burst_plans,
    piezo_um_to_dac,
)
from control.piezo import PiezoStage
from control.sequencer_program import StackAxisType

NZ = 3
DZ_UM = 1.5
PIEZO_RANGE_UM = 300
START_UM = 20.0
# What the controller steps the piezo by per layer: whole DAC counts (327 of 327.675). The frames are recorded there.
STEP_UM = int(65535 * DZ_UM / PIEZO_RANGE_UM) * PIEZO_RANGE_UM / 65535


class _FakeStage:
    def get_pos(self):
        return squid.abc.Pos(x_mm=10.0, y_mm=20.0, z_mm=1.0, theta_rad=None)


def _channel(name, exposure_ms, filter_position=None):
    ch = MagicMock()
    ch.name = name
    ch.exposure_time = exposure_ms
    ch.analog_gain = 10.0
    ch.filter_position = filter_position
    ch.z_offset_um = 0.0
    return ch


def _worker(channels, z_stack_order, *, failing=(), laser_af_per_stack=False, nz=NZ):
    """failing: burst keys (channel name, attempt number) whose run fails with an injected reason."""
    w = MultiPointWorker.__new__(MultiPointWorker)
    w._stepper_stack = None  # no stepper-sequenced stack is held
    w.selected_configurations = channels
    w.z_stack_order = z_stack_order
    w.NZ = nz
    w.deltaZ = DZ_UM / 1000
    w.Nt = 1
    w.time_point = 0
    w.do_reflection_af = laser_af_per_stack
    w.do_autofocus = False
    w.laser_af_per_stack = laser_af_per_stack
    w.use_piezo = True
    w.piezo = PiezoStage(MagicMock(), {"OBJECTIVE_PIEZO_RANGE_UM": PIEZO_RANGE_UM})
    w.piezo.move_to(START_UM)
    w.z_piezo_um = START_UM
    w.stage = _FakeStage()
    w.camera = MagicMock()
    w.liveController = MagicMock()
    w.microcontroller = MagicMock()
    w.wait_till_operation_is_completed = MagicMock()
    w._log = MagicMock()
    w.callbacks = MagicMock()
    w._last_time_point_z_pos = {}
    w.af_fov_count = 0
    w._applied_config = None
    w._burst_configs = None
    w._sequenced_program = None
    plans = [
        ChannelPlan(name=ch.name, exposure_ms=ch.exposure_time, source_code=11 + i, dac_percent=50.0, z_offset_um=0.0)
        for i, ch in enumerate(channels)
    ]
    w._burst_channel_plans = plans
    w._stack_plan = StackPlan.for_acquisition(
        nz=nz, stack_axis=StackAxisType.PIEZO, piezo_range_um=PIEZO_RANGE_UM, piezo_flip=False
    )
    w._program_kwargs = dict(
        n_layers=nz,
        dz_um=DZ_UM,
        stack=w._stack_plan,
        z_settle_ms=20,
        intensity_factor=1.0,
        wait_timeout_s=5.0,
        illum_lead_us=0,
    )
    w._sequenced_bursts = burst_plans(z_stack_order, len(plans))
    w.camera.get_strobe_time.return_value = 0.0
    w._burst_dispatcher = MagicMock()
    w.update_coordinates_dataframe = MagicMock()
    w.abort_requested_fn = lambda: False
    w.handle_acquisition_abort = MagicMock()
    w._ask_user_to_intervene = MagicMock()
    w._re_anchor_before_stack = MagicMock(return_value=True)
    w.runs = []  # one record per _run_sequenced_burst call
    attempts = {}

    def run(captures, stack_start, channel):
        key = captures[0].configuration.name
        attempts[key] = attempts.get(key, 0) + 1
        program = w.microcontroller.seq_upload.call_args[0][0]  # what the controller holds for this burst
        w.runs.append(
            dict(
                captures=[(c.z_index, c.configuration.name, c.configuration_idx, c.z_piezo_um) for c in captures],
                stack_start=stack_start,
                channel=channel,
                uploads=w.microcontroller.seq_upload.call_count,
                program_channels=len(program.channels),
                strobe_us=program.cameras[0].strobe_delay_us,
                exposure_ms=w.camera.set_exposure_time.call_args[0][0],
                filter_for=w.liveController.apply_emission_filter.call_args[0][0].name,
            )
        )
        if (key, attempts[key]) in failing:
            return None, "injected failure"
        return [(MagicMock(), c) for c in captures], None

    w._run_sequenced_burst = run
    return w


A = _channel("A", exposure_ms=5, filter_position=2)
B = _channel("B", exposure_ms=20, filter_position=3)
EXPECTED_STACK_START = piezo_um_to_dac(START_UM, PIEZO_RANGE_UM, False)


def test_z_first_runs_one_single_channel_burst_per_channel_in_channel_order():
    w = _worker([A, B], "Z FIRST")

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert [r["captures"] for r in w.runs] == [
        [(z, "A", 0, START_UM + z * STEP_UM) for z in range(NZ)],
        [(z, "B", 1, START_UM + z * STEP_UM) for z in range(NZ)],
    ]
    # the controller returned the piezo after the first burst, so the second starts where the first did
    assert [r["stack_start"] for r in w.runs] == [EXPECTED_STACK_START] * 2
    assert w.z_piezo_um == START_UM


def test_z_first_runs_each_channel_of_the_one_uploaded_program_with_its_own_settings():
    w = _worker([A, B], "Z FIRST")

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert [r["channel"] for r in w.runs] == [0, 1]  # SEQ_RUN's channel selector, no program per burst
    # One program, uploaded once (by the first burst here; the preparation is not run in this fixture) and
    # not again: the strobe delay is the same for both channels, so the second burst's program equals it.
    assert w.microcontroller.seq_upload.call_count == 1
    assert [r["exposure_ms"] for r in w.runs] == [5, 20]
    assert [r["filter_for"] for r in w.runs] == ["A", "B"]


def test_a_single_channel_acquisition_runs_the_whole_program_in_either_order():
    for order in ("Z FIRST", "CHANNEL FIRST"):
        w = _worker([A], order)
        w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)
        assert [r["channel"] for r in w.runs] == [None]


def test_z_first_hands_each_burst_to_the_dispatcher_with_its_place_in_the_acquisition():
    w = _worker([A, B], "Z FIRST")

    w._acquire_sequenced_stack("A1", "/tmp", 1, af_succeeded=True)

    first_indices = [call.args[0][1] for call in w._burst_dispatcher.submit.call_args_list]
    assert first_indices == [1 * NZ * 2 + 0 * NZ, 1 * NZ * 2 + 1 * NZ]


def test_z_first_writes_the_per_z_bookkeeping_once_not_per_channel():
    w = _worker([A, B], "Z FIRST")

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert [call.args[1] for call in w.update_coordinates_dataframe.call_args_list] == list(range(NZ))
    assert w.af_fov_count == NZ


def test_channel_first_is_one_burst_of_every_channel():
    w = _worker([A, B], "CHANNEL FIRST")

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)
    w._acquire_sequenced_stack("A1", "/tmp", 1, af_succeeded=True)

    assert [r["captures"] for r in w.runs] == [
        [(z, name, idx, START_UM + z * STEP_UM) for z in range(NZ) for idx, name in enumerate("AB")]
    ] * 2
    assert [r["channel"] for r in w.runs] == [None, None]
    assert w.microcontroller.seq_upload.call_count == 1  # once, by the first burst; the second FOV re-uses it
    assert [r["exposure_ms"] for r in w.runs] == [20, 20]  # the longest, set once
    assert w.camera.set_exposure_time.call_count == 1


def test_a_failed_burst_is_retried_alone():
    w = _worker([A, B], "Z FIRST", failing={("B", 1)})

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert [r["captures"][0][1] for r in w.runs] == ["A", "B", "B"]
    assert w._burst_dispatcher.submit.call_count == 2
    assert not w._ask_user_to_intervene.called


def test_a_burst_that_fails_three_times_asks_the_user_and_stops():
    w = _worker([A, B], "Z FIRST", failing={("A", 1), ("A", 2), ("A", 3)})

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert [r["captures"][0][1] for r in w.runs] == ["A", "A", "A"]  # B never ran
    assert w._ask_user_to_intervene.called
    assert not w._burst_dispatcher.submit.called


def test_a_failed_burst_puts_the_piezo_back_at_the_stack_start():
    """The engine's fail() leaves the piezo at the last plane it commanded (only Done and a cancel return to
    the start) while the worker's cache says the stack start; every failed attempt moves it back there, so
    the retry and the next acquisition start where the cache says."""
    w = _worker([A, B], "Z FIRST", failing={("A", 1), ("A", 2), ("A", 3)})
    moves_before = w.piezo._mc.set_piezo_um.call_count  # the fixture's own move to START_UM

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    moves = w.piezo._mc.set_piezo_um.call_args_list[moves_before:]
    assert [m.args[0] for m in moves] == [START_UM] * 3
    assert w.piezo.position == START_UM


def test_a_controller_that_did_not_stop_goes_straight_to_the_user():
    """The burst's cancel got no answer from the controller: no retry and no piezo move, since the controller
    may still own both; the user is told why."""
    w = _worker([A, B], "Z FIRST")
    moves_before = w.piezo._mc.set_piezo_um.call_count

    def run(captures, stack_start, channel):
        w.runs.append(captures[0].configuration.name)
        raise ControllerDidNotStop("the controller did not report it over")

    w._run_sequenced_burst = run

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert w.runs == ["A"]
    w._ask_user_to_intervene.assert_called_once()
    assert "did not report it over" in w._ask_user_to_intervene.call_args.args[0]
    assert w.piezo._mc.set_piezo_um.call_count == moves_before


def test_a_failed_flat_burst_on_a_piezo_system_leaves_the_piezo_alone():
    """A flat program (one plane) never drives the piezo, so a failed burst has nothing to put back: no move,
    and the host's piezo record stays what laser AF left. The controller is told a stack start of 0, which it
    ignores."""
    w = _worker([A, B], "CHANNEL FIRST", failing={("A", 1), ("A", 2), ("A", 3)}, nz=1)
    moves_before = w.piezo._mc.set_piezo_um.call_count

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert w.piezo._mc.set_piezo_um.call_count == moves_before
    assert w.z_piezo_um == START_UM
    assert [run["stack_start"] for run in w.runs] == [0, 0, 0]
    w._ask_user_to_intervene.assert_called_once()


def test_a_single_plane_z_first_acquisition_runs_one_burst_per_channel_of_one_flat_program():
    """At one plane the Z FIRST model holds: one burst per channel, each selecting its channel of the ONE flat
    program the controller holds (the emission filter and laser AF per stack happen between bursts, as for a
    stack), with no stack start and the piezo's record untouched."""
    w = _worker([A, B], "Z FIRST", nz=1)

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert [run["channel"] for run in w.runs] == [0, 1]
    assert [run["program_channels"] for run in w.runs] == [2, 2]
    assert [run["uploads"] for run in w.runs] == [1, 1]  # one upload, held across the bursts
    assert [run["stack_start"] for run in w.runs] == [0, 0]
    assert [run["captures"] for run in w.runs] == [[(0, "A", 0, START_UM)], [(0, "B", 1, START_UM)]]
    assert [run["exposure_ms"] for run in w.runs] == [A.exposure_time, B.exposure_time]
    assert w.z_piezo_um == START_UM
    assert w.update_coordinates_dataframe.call_count == 1  # one plane, written after the first burst only


def _from_center_worker_whose_controller_never_reports_the_cancel_over():
    """The fixture's worker on acquire_at_position's way in (From Center, piezo), with the real _run_sequenced_burst
    and a controller that answers neither the run's wait nor the cancel: the burst ends in ControllerDidNotStop the
    way _stop_unresolved_sequence leaves it, the run latched unresolved."""
    w = _worker([A, B], "CHANNEL FIRST")
    w._run_sequenced_burst = MultiPointWorker._run_sequenced_burst.__get__(w)
    w._ready_for_next_trigger = threading.Event()
    w._ready_for_next_trigger.set()
    w._image_callback_idle = threading.Event()
    w._image_callback_idle.set()
    w._pending_captures = PendingCaptures()
    w._sequence_unresolved = False
    w._frame_wait_timeout_s = lambda: 0.001
    w._sequenced_burst_timeout_s = lambda *_: 1.0
    w._overdue_cancel_wait_s = lambda: 0.0  # the cancel wait never asks: the word is first asked for at the climb
    w._sleep = lambda seconds: None

    def overrun(timeout):
        raise TimeoutError("the hardware sequence did not finish")

    w._wait_for_sequence = overrun
    w.microcontroller.reported_idle_since_last_command.return_value = False
    w.use_piezo = True
    w.z_stacking_config = "FROM CENTER"
    w._timepoint_fov_count = 0
    w.perform_autofocus = MagicMock(return_value=True)
    w.prepare_z_stack = MagicMock()
    w.move_z_back_after_stack = MagicMock()
    return w


def test_after_a_controller_that_did_not_stop_the_from_center_climb_is_left_alone():
    """The From Center climb back to the centre is a piezo move under a controller that may still be running the
    stack. It waits for the controller's word like every other hardware step after ControllerDidNotStop; without
    the word the piezo is left where the controller has it."""
    w = _from_center_worker_whose_controller_never_reports_the_cancel_over()

    w.acquire_at_position("A1", "/tmp", 0)

    w._ask_user_to_intervene.assert_called_once()
    w.move_z_back_after_stack.assert_not_called()
    assert w.hardware_sequence_unresolved()


def test_after_the_controllers_late_word_the_from_center_climb_goes_ahead():
    w = _from_center_worker_whose_controller_never_reports_the_cancel_over()
    w.microcontroller.reported_idle_since_last_command.return_value = True  # has come when the climb is due

    w.acquire_at_position("A1", "/tmp", 0)

    w._ask_user_to_intervene.assert_called_once()  # the run still stops: the burst was given up without a retry
    w.move_z_back_after_stack.assert_called_once_with(0)
    assert not w.hardware_sequence_unresolved()


def test_an_abort_after_a_failed_burst_still_puts_the_piezo_back():
    """A failed burst leaves the piezo at the last plane the controller commanded. An abort that lands on that
    failure must not skip the move back: the next acquisition starts from where the cache says."""
    w = _worker([A, B], "Z FIRST", failing={("A", 1)})
    w.abort_requested_fn = lambda: len(w.runs) >= 1  # the abort lands on the failed burst
    moves_before = w.piezo._mc.set_piezo_um.call_count

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert [r["captures"][0][1] for r in w.runs] == ["A"]
    moves = w.piezo._mc.set_piezo_um.call_args_list[moves_before:]
    assert [m.args[0] for m in moves] == [START_UM]
    assert w.handle_acquisition_abort.called
    w._ask_user_to_intervene.assert_not_called()


def test_af_per_stack_re_anchors_before_every_burst_but_the_first():
    w = _worker([A, B], "Z FIRST", laser_af_per_stack=True)

    def re_anchor(config, region_id, fov, af_succeeded):
        w.piezo.move_to(25.0)  # the laser AF controller moves the piezo directly ...
        w.z_piezo_um = 25.0  # ... and _laser_af_anchor re-reads the cache
        return True

    w._re_anchor_before_stack.side_effect = re_anchor

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert [call.args[0].name for call in w._re_anchor_before_stack.call_args_list] == ["B"]
    assert [r["stack_start"] for r in w.runs] == [
        EXPECTED_STACK_START,
        piezo_um_to_dac(25.0, PIEZO_RANGE_UM, False),
    ]
    assert w.runs[1]["captures"][0][3] == 25.0


def test_an_abort_between_bursts_stops_before_the_next_run():
    w = _worker([A, B], "Z FIRST")
    w.abort_requested_fn = lambda: len(w.runs) >= 1

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert [r["captures"][0][1] for r in w.runs] == ["A"]
    assert w.handle_acquisition_abort.called


def test_each_burst_program_carries_the_strobe_delay_for_its_own_exposure():
    """A camera's trigger latency can depend on the exposure (the ToupCam's does, in global reset), and the
    program's strobe delay is read from the camera. So it is read after the camera is set up for the burst,
    once per burst, not once per acquisition before any exposure was set."""
    w = _worker([A, B], "Z FIRST")
    w.camera.set_exposure_time.side_effect = lambda exposure_ms: setattr(w.camera, "exposure_ms", exposure_ms)
    w.camera.get_strobe_time.side_effect = lambda: 0.1 * w.camera.exposure_ms  # 0.5 ms for A, 2 ms for B

    w._acquire_sequenced_stack("A1", "/tmp", fov=0, af_succeeded=True)

    assert [(r["exposure_ms"], r["strobe_us"]) for r in w.runs] == [(5, 500), (20, 2000)]
    assert w.microcontroller.seq_upload.call_count == 2
