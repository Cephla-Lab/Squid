"""Pure logic of hardware-sequenced acquisition: what the per-frame host loop used to do, resolved
up front into one MCU program; when a burst may run at all; and when a finished burst may be saved.
"""

from unittest.mock import MagicMock

import pytest

from control.core.sequenced_acquisition import (
    BurstOutcome,
    BurstPlan,
    ChannelPlan,
    EmissionFilterUnit,
    MAX_ATTEMPTS_PER_FOV,
    PIEZO_DAC_ID,
    StackPlan,
    build_program,
    burst_failure_reason,
    burst_plans,
    camera_record,
    ineligibility_reason,
    intensity_percent_to_dac,
    intervention_message,
    outcome_after_failed_burst,
    piezo_step_lsb,
    piezo_um_to_dac,
)
from control._def import AXIS
from control.sequencer_program import (
    NONE_ID,
    Order,
    SeqCameraSpec,
    SeqError,
    SeqLoopSpec,
    SeqState,
    SequencerStatus,
    StackAxisType,
    TriggerMode,
)
from squid.config import AxisConfig, DirectionSign

CAMERA = SeqCameraSpec(
    trigger_mode=TriggerMode.LEVEL,
    ready_line=0,
    ready_active_high=True,
    readout_overlap_safe=True,
    strobe_delay_us=300,
    readout_time_us=25_000,
)


def plan(
    name="Fluorescence 488 nm Ex",
    exposure_ms=20.0,
    source_code=12,
    dac_percent=50.0,
    z_offset_um=0.0,
    filter_position=None,
    iris=(None, None),
):
    return ChannelPlan(
        name=name,
        exposure_ms=exposure_ms,
        source_code=source_code,
        dac_percent=dac_percent,
        z_offset_um=z_offset_um,
        filter_position=filter_position,
        iris=iris,
    )


# The units a channel switch moves in the software path (LiveController.emission_filter_unit()).
XLIGHT = EmissionFilterUnit("XLight", applies_iris=True)
WHEEL = EmissionFilterUnit("SQUID emission filter wheel", applies_iris=False)


# --- the arithmetic must equal what the per-frame commands do today -------------------------------


def test_intensity_matches_set_illumination_then_the_firmware_factor():
    # host: int(percent/100*65535); firmware: uint16(u16 * float(factor_byte)/100)
    assert intensity_percent_to_dac(100.0, 1.0) == 65535
    assert intensity_percent_to_dac(0.0, 0.6) == 0
    assert intensity_percent_to_dac(50.0, 1.0) == 32767
    assert intensity_percent_to_dac(100.0, 0.6) == int(65535 * 0.6)  # 39321
    assert intensity_percent_to_dac(50.0, 0.6) == 19660  # 32767 * 0.6 = 19660.2 -> truncated


def test_intensity_factor_is_clamped_and_quantized_like_the_host_command():
    assert intensity_percent_to_dac(100.0, 5.0) == 65535  # > 1 clamps to 1
    assert intensity_percent_to_dac(100.0, 0.604) == intensity_percent_to_dac(100.0, 0.6)  # sent as a whole percent
    assert intensity_percent_to_dac(100.0, -1.0) == intensity_percent_to_dac(100.0, 0.01)


def test_piezo_conversion_matches_set_piezo_um():
    assert piezo_um_to_dac(0.0, 300, flip=False) == 0
    assert piezo_um_to_dac(300.0, 300, flip=False) == 65535
    assert piezo_um_to_dac(150.0, 300, flip=False) == int(65535 * 0.5)
    assert piezo_um_to_dac(20.0, 300, flip=True) == 65535 - int(65535 * (20.0 / 300))


def test_piezo_step_is_signed_by_the_flip():
    assert piezo_step_lsb(1.0, 300, flip=False) == int(65535 / 300)  # 218
    assert piezo_step_lsb(1.0, 300, flip=True) == -218
    assert piezo_step_lsb(-1.5, 300, flip=False) == -int(65535 * 1.5 / 300)


def test_the_piezo_step_is_truncated_so_a_full_range_stack_stays_inside_the_dac():
    # 0, 150, 300 um on a 300 um piezo: rounding the step up (32768) would put the last layer at 65536,
    # which the controller refuses; truncating keeps every layer at or below the software path's target.
    assert piezo_step_lsb(150.0, 300, flip=False) == 32767 == piezo_um_to_dac(150.0, 300, flip=False)
    for n_layers, dz_um in ((3, 150.0), (5, 75.0), (101, 3.0)):
        program = build_program(
            [plan(source_code=11)],
            n_layers=n_layers,
            dz_um=dz_um,
            stack=StackPlan.for_acquisition(
                nz=n_layers, stack_axis=StackAxisType.PIEZO, piezo_range_um=300, piezo_flip=False
            ),
            z_settle_ms=20,
            intensity_factor=1.0,
            camera=CAMERA,
            wait_timeout_s=5.0,
        )
        program.check_stack_range(piezo_um_to_dac(0.0, 300, flip=False))  # what SeqEngine::start checks
        last = piezo_um_to_dac(0.0, 300, flip=False) + (n_layers - 1) * program.loop.dz
        assert last <= piezo_um_to_dac((n_layers - 1) * dz_um, 300, flip=False) <= 65535


# --- program building ---------------------------------------------------------------------------


def test_build_program_resolves_each_channel_to_ttl_port_dac_and_intensity():
    channels = [
        plan(source_code=11, dac_percent=100.0, exposure_ms=10.0),
        plan(source_code=14, dac_percent=50.0, exposure_ms=25.5),  # D3 is source 14, NOT 13
        plan(source_code=13, dac_percent=25.0, exposure_ms=5.0),  # D4 is source 13
    ]
    program = build_program(
        channels,
        n_layers=10,
        dz_um=1.5,
        stack=StackPlan.for_acquisition(nz=10, stack_axis=StackAxisType.PIEZO, piezo_range_um=300, piezo_flip=False),
        z_settle_ms=20,
        intensity_factor=0.6,
        camera=CAMERA,
        wait_timeout_s=5.0,
    )
    assert program.loop.stack_axis_type == StackAxisType.PIEZO
    assert program.loop.stack_axis_id == PIEZO_DAC_ID == 7
    assert program.loop.order == Order.CHANNELS_INNER  # the worker's loop nesting: z outer, channel inner
    assert program.loop.n_layers == 10
    assert program.loop.dz == int(65535 * 1.5 / 300)
    assert program.loop.z_settle_us == 20_000
    assert program.loop.return_to_start is True
    assert program.wait_timeout_us == 5_000_000
    assert program.cameras == (CAMERA,)

    d1, d3, d4 = program.channels
    assert (d1.illum_ttl_mask, d1.intensity_dac) == (0b00001, 0)
    assert (d3.illum_ttl_mask, d3.intensity_dac) == (0b00100, 2)
    assert (d4.illum_ttl_mask, d4.intensity_dac) == (0b01000, 3)
    assert d1.exposure_us == 10_000 and d3.exposure_us == 25_500
    assert d3.intensity == intensity_percent_to_dac(50.0, 0.6)
    assert all(c.camera_mask == 1 for c in program.channels)
    program.validate()  # and it is a program the MCU will accept


def test_build_program_carries_per_channel_z_offsets_in_piezo_lsb():
    program = build_program(
        [plan(), plan(name="Fluorescence 638 nm Ex", source_code=13, z_offset_um=2.0)],
        n_layers=3,
        dz_um=1.0,
        stack=StackPlan.for_acquisition(nz=3, stack_axis=StackAxisType.PIEZO, piezo_range_um=300, piezo_flip=True),
        z_settle_ms=20,
        intensity_factor=1.0,
        camera=CAMERA,
        wait_timeout_s=5.0,
    )
    assert program.loop.dz == -218
    assert program.channels[0].z_offset == 0
    assert program.channels[1].z_offset == piezo_step_lsb(2.0, 300, flip=True)


def test_build_program_applies_the_illumination_lead_to_every_channel():
    channels = [plan(source_code=11), plan(source_code=12)]
    kwargs = dict(
        n_layers=3,
        dz_um=1.5,
        stack=StackPlan.for_acquisition(nz=3, stack_axis=StackAxisType.PIEZO, piezo_range_um=300, piezo_flip=False),
        z_settle_ms=20,
        intensity_factor=0.6,
        camera=CAMERA,
        wait_timeout_s=5.0,
    )
    assert [c.illum_lead_us for c in build_program(channels, **kwargs).channels] == [0, 0]  # the default: no lead
    with_lead = build_program(channels, illum_lead_us=100, **kwargs)
    assert [c.illum_lead_us for c in with_lead.channels] == [100, 100]
    with_lead.validate()


def test_build_program_rejects_a_source_the_mcu_cannot_strobe():
    with pytest.raises(ValueError, match="source code 0"):
        build_program(
            [plan(name="BF LED matrix full", source_code=0)],
            n_layers=1,
            dz_um=0,
            stack=StackPlan.for_acquisition(nz=1, stack_axis=StackAxisType.PIEZO, piezo_range_um=300, piezo_flip=False),
            z_settle_ms=20,
            intensity_factor=1.0,
            camera=CAMERA,
            wait_timeout_s=5.0,
        )


# --- StackPlan: how one burst drives its z axis, decided once per acquisition ---------------------


def test_stack_plan_is_flat_for_a_single_plane_with_or_without_a_piezo():
    assert (
        StackPlan.for_acquisition(nz=1, stack_axis=StackAxisType.PIEZO, piezo_range_um=None, piezo_flip=False).axis
        == StackAxisType.NONE
    )
    assert (
        StackPlan.for_acquisition(nz=1, stack_axis=StackAxisType.PIEZO, piezo_range_um=300, piezo_flip=False).axis
        == StackAxisType.NONE
    )
    assert (
        StackPlan.for_acquisition(nz=3, stack_axis=StackAxisType.PIEZO, piezo_range_um=300, piezo_flip=False).axis
        == StackAxisType.PIEZO
    )
    with pytest.raises(ValueError, match="piezo"):
        StackPlan.for_acquisition(nz=3, stack_axis=StackAxisType.PIEZO, piezo_range_um=None, piezo_flip=False)


def test_only_a_piezo_stack_drives_the_piezo():
    """The burst path asks the plan, not the piezo's presence: a flat program on a piezo system leaves it alone."""
    assert not StackPlan.for_acquisition(
        nz=1, stack_axis=StackAxisType.PIEZO, piezo_range_um=None, piezo_flip=False
    ).drives_piezo
    assert not StackPlan.for_acquisition(
        nz=1, stack_axis=StackAxisType.PIEZO, piezo_range_um=300, piezo_flip=False
    ).drives_piezo
    assert StackPlan.for_acquisition(
        nz=3, stack_axis=StackAxisType.PIEZO, piezo_range_um=300, piezo_flip=False
    ).drives_piezo


def test_a_hand_built_piezo_plan_needs_the_piezo_range():
    with pytest.raises(ValueError, match="piezo range"):
        StackPlan(StackAxisType.PIEZO, None, False)
    assert StackPlan(StackAxisType.NONE, None, False).piezo_range_um is None  # a flat plan without a piezo is fine


def z_axis(sign=1):
    """A Z stepper axis with 0.09375 um microsteps: 0.3 mm pitch, 200 full steps, 16 microsteps, no encoder."""
    return AxisConfig(
        MOVEMENT_SIGN=DirectionSign(sign),
        USE_ENCODER=False,
        ENCODER_SIGN=DirectionSign.DIRECTION_SIGN_POSITIVE,
        ENCODER_STEP_SIZE=0.0001,
        FULL_STEPS_PER_REV=200,
        SCREW_PITCH=0.3,
        MICROSTEPS_PER_STEP=16,
        MAX_SPEED=3.8,
        MAX_ACCELERATION=100,
        MIN_POSITION=0.05,
        MAX_POSITION=6.0,
        PID=None,
    )


def stepper_plan(sign=1, nz=5):
    return StackPlan.for_acquisition(
        nz=nz,
        stack_axis=StackAxisType.STEPPER,
        piezo_range_um=None,
        piezo_flip=False,
        z_axis=z_axis(sign),
        stepper_axis_id=AXIS.Z,
    )


def stepper_program(dz_um=1.5, n_layers=5, sign=1, channels=None):
    return build_program(
        channels or [plan()],
        n_layers=n_layers,
        dz_um=dz_um,
        stack=stepper_plan(sign, nz=n_layers),
        z_settle_ms=20,
        intensity_factor=1.0,
        camera=CAMERA,
        wait_timeout_s=5.0,
    )


def test_a_stepper_program_steps_z_in_microsteps_and_leaves_the_return_to_the_host():
    loop = stepper_program(dz_um=1.5).loop
    assert (loop.stack_axis_type, loop.stack_axis_id, loop.dz, loop.n_layers) == (StackAxisType.STEPPER, AXIS.Z, 16, 5)
    # The settle is the program's (after every in-position); the way back is the host's, because going down
    # reverses the screw and the controller cannot take out the backlash.
    assert (loop.z_settle_us, loop.return_to_start) == (20_000, False)


def test_the_stepper_step_follows_the_movement_sign():
    """Up in the sample is down in the counter on a stage with a negative movement sign."""
    assert stepper_program(dz_um=1.5, sign=-1).loop.dz == -16


def test_a_step_that_does_not_divide_into_microsteps_is_quantized():
    stack = stepper_plan()
    assert stack.dz_lsb(1.4) == 15  # 14.93 microsteps
    assert stack.stepper_step_um(1.4) == pytest.approx(1.40625)
    assert stepper_plan(sign=-1).stepper_step_um(1.4) == pytest.approx(1.40625)  # a spacing, whatever the sign


def test_plane_positions_come_from_the_quantized_targets():
    """What the controller steps to, not start + layer x the requested step: that drifts by the rounding."""
    stack = stepper_plan()
    assert stack.stepper_plane_z_mm(10667, 2, 1.4) == pytest.approx(z_axis().convert_to_real_units(10697))
    assert stack.stepper_plane_z_mm(10667, 0, 1.4) == pytest.approx(z_axis().convert_to_real_units(10667))
    assert stepper_plan(sign=-1).stepper_plane_z_mm(-10667, 2, 1.4) == pytest.approx(
        z_axis(-1).convert_to_real_units(-10697)
    )


def test_a_stepper_plan_refuses_a_channel_z_offset():
    """The offset would be a step down and up again inside every layer; such acquisitions are ineligible."""
    assert stepper_plan().z_offset_lsb(0) == 0
    with pytest.raises(ValueError, match="z offset"):
        stepper_plan().z_offset_lsb(1.5)
    with pytest.raises(ValueError, match="z offset"):
        stepper_program(channels=[plan(), plan(name="Fluorescence 638 nm Ex", source_code=13, z_offset_um=1.5)])


def test_a_stepper_plan_needs_its_axis():
    with pytest.raises(ValueError, match="Z axis"):
        StackPlan(StackAxisType.STEPPER, None, False)
    with pytest.raises(ValueError, match="Z axis"):
        StackPlan(StackAxisType.STEPPER, None, False, z_axis=z_axis())
    with pytest.raises(ValueError, match="Z axis"):
        StackPlan(StackAxisType.STEPPER, None, False, stepper_axis_id=AXIS.Z)


def test_only_a_stepper_stack_drives_the_stepper():
    assert stepper_plan().drives_stepper and not stepper_plan().drives_piezo
    assert not stepper_plan(nz=1).drives_stepper  # one plane on a stepper system is a flat program
    assert stepper_plan(nz=1).axis == StackAxisType.NONE
    assert not StackPlan.for_acquisition(
        nz=3, stack_axis=StackAxisType.PIEZO, piezo_range_um=300, piezo_flip=False
    ).drives_stepper


def test_a_stepper_stack_starts_at_the_counter_not_at_a_dac_code():
    """SEQ_RUN's start for a stepper is the Z counter the worker reads; the plan has no position to convert."""
    with pytest.raises(ValueError, match="counter"):
        stepper_plan().start_dac(20.0)


def test_a_stack_needs_an_axis_the_controller_drives():
    with pytest.raises(ValueError, match="not driven by the controller"):
        StackPlan.for_acquisition(nz=3, stack_axis=None, piezo_range_um=None, piezo_flip=False)
    # One plane needs none.
    assert StackPlan.for_acquisition(nz=1, stack_axis=None, piezo_range_um=None, piezo_flip=False).axis == (
        StackAxisType.NONE
    )


def test_the_laser_af_region_offset_a_flat_burst_follows_is_settled_by_the_controller(monkeypatch):
    """A flat program sends z_settle_us = 0 (StackPlan.settle_us): the one settle between a FOV's open-loop
    laser-AF region offset and the burst's first exposure is the laser AF controller's own, which #885 adds
    (apply_relative_offset_um waits MULTIPOINT_PIEZO_DELAY_MS with a piezo). On a base without #885 this test is
    red: this branch must not merge before it."""
    import control._def
    import control.core.laser_auto_focus_controller as laf

    events = []
    monkeypatch.setattr(laf.time, "sleep", lambda seconds: events.append(("sleep", seconds)))
    piezo = MagicMock()
    piezo.move_relative.side_effect = lambda um: events.append(("move", um))
    live_controller = MagicMock()
    live_controller.microscope.config_repo.current_profile = None  # nothing cached to load
    controller = laf.LaserAutofocusController(
        microcontroller=MagicMock(), camera=MagicMock(), liveController=live_controller, stage=MagicMock(), piezo=piezo
    )

    controller.apply_relative_offset_um(3.0)

    assert events == [("move", 3.0), ("sleep", control._def.MULTIPOINT_PIEZO_DELAY_MS / 1000)]


def test_flat_stack_start_is_zero_and_a_piezo_start_converts():
    flat = StackPlan.for_acquisition(nz=1, stack_axis=StackAxisType.PIEZO, piezo_range_um=None, piezo_flip=False)
    assert flat.start_dac(None) == 0 and flat.start_dac(12.0) == 0
    stack = StackPlan.for_acquisition(nz=3, stack_axis=StackAxisType.PIEZO, piezo_range_um=300, piezo_flip=False)
    assert stack.start_dac(150.0) == piezo_um_to_dac(150.0, 300, flip=False)
    with pytest.raises(ValueError):
        stack.start_dac(None)


@pytest.mark.parametrize(
    "piezo_range_um, z_settle_us",
    [(None, 0), (300, 0)],
    ids=[
        "no piezo: nothing to settle",
        "piezo present: still nothing, the program moves nothing (the worker settles its own moves)",
    ],
)
def test_build_program_emits_a_flat_none_loop_for_a_single_plane(piezo_range_um, z_settle_us):
    program = build_program(
        [plan(source_code=11), plan(source_code=12)],
        n_layers=1,
        dz_um=0,
        stack=StackPlan.for_acquisition(
            nz=1, stack_axis=StackAxisType.PIEZO, piezo_range_um=piezo_range_um, piezo_flip=False
        ),
        z_settle_ms=20,
        intensity_factor=1.0,
        camera=CAMERA,
        wait_timeout_s=5.0,
    )
    assert program.loop == SeqLoopSpec(
        stack_axis_type=StackAxisType.NONE,
        stack_axis_id=NONE_ID,
        dz=0,
        n_layers=1,
        order=Order.CHANNELS_INNER,
        z_settle_us=z_settle_us,
        return_to_start=False,
    )
    assert [c.z_offset for c in program.channels] == [0, 0]
    program.validate()


def test_build_program_refuses_a_flat_stack_for_more_than_one_layer():
    with pytest.raises(ValueError, match="one layer"):
        build_program(
            [plan()],
            n_layers=3,
            dz_um=1.0,
            stack=StackPlan.for_acquisition(nz=1, stack_axis=StackAxisType.PIEZO, piezo_range_um=300, piezo_flip=False),
            z_settle_ms=20,
            intensity_factor=1.0,
            camera=CAMERA,
            wait_timeout_s=5.0,
        )


def test_a_flat_run_without_a_piezo_is_eligible():
    assert ineligibility_reason(**eligible_kwargs(stack_axis=None, nz=1)) is None


# --- eligibility: decided once per acquisition, and it always says WHY ---------------------------


def eligible_kwargs(**overrides):
    kwargs = dict(
        firmware_supports_sequencer=True,
        trigger_is_hardware=True,
        stack_axis=StackAxisType.PIEZO,
        global_reset_active=True,
        intensity_is_mcu_dac=True,
        shutter_is_mcu_ttl=True,
        channels=[plan(source_code=11), plan(source_code=12)],
        camera_gains=[10.0, 10.0],
        burst_bytes=400_000_000,
        byte_budget=2_000_000_000,
        use_ready_line=False,
        camera_drives_ready_line=False,
        z_stack_order="CHANNEL FIRST",
        nz=3,
        dz_um=1.0,
        piezo_range_um=300.0,
        emission_filter_unit=None,
        nl5_configured=False,
    )
    kwargs.update(overrides)
    return kwargs


def stepper_kwargs(**overrides):
    """A 1.5 um stack on the Z stepper that passes every check: 16 microsteps of 0.09375 um, upward, FROM BOTTOM."""
    kwargs = dict(
        stack_axis=StackAxisType.STEPPER,
        piezo_range_um=None,
        dz_um=1.5,
        dz_usteps=16,
        ustep_um=0.09375,
        z_stacking_config="FROM BOTTOM",
        z_axis_uses_encoder=False,
        z_reports_counter=True,
    )
    kwargs.update(overrides)
    return kwargs


def test_a_plain_fluorescence_piezo_stack_is_eligible():
    assert ineligibility_reason(**eligible_kwargs()) is None


def test_a_from_top_piezo_stack_stays_eligible():
    """The direction rule is the stepper's (backlash); the piezo steps either way."""
    assert ineligibility_reason(**eligible_kwargs(z_stacking_config="FROM TOP", dz_um=-1.0)) is None


@pytest.mark.parametrize("z_stack_order", ["CHANNEL FIRST", "Z FIRST"])
@pytest.mark.parametrize("z_stacking_config", ["FROM BOTTOM", "FROM CENTER"])
def test_a_plain_stepper_stack_is_eligible(z_stack_order, z_stacking_config):
    kwargs = stepper_kwargs(z_stack_order=z_stack_order, z_stacking_config=z_stacking_config)
    assert ineligibility_reason(**eligible_kwargs(**kwargs)) is None


def test_a_stepper_stack_under_a_laser_autofocus_that_corrects_with_the_piezo_is_not_sequenced():
    """The stage rests on the stack bottom between FOVs and takes its next reference from where the autofocus
    left Z. An autofocus that moves the piezo leaves the stage on the bottom: every From Center FOV would start
    half a stack lower than the one before, with the piezo climbing to make up for it."""
    reason = ineligibility_reason(**eligible_kwargs(**stepper_kwargs(laser_af_moves_piezo=True)))
    assert reason == (
        "laser autofocus corrects focus with the piezo while the stack steps the Z stepper: the stage would not "
        "follow the focus"
    )
    # The piezo's own stacks, and a single plane, are not concerned.
    assert ineligibility_reason(**eligible_kwargs(laser_af_moves_piezo=True)) is None
    assert ineligibility_reason(**eligible_kwargs(**stepper_kwargs(nz=1, laser_af_moves_piezo=True))) is None


@pytest.mark.parametrize("z_stack_order", ["CHANNEL FIRST", "Z FIRST"])
def test_a_single_plane_on_a_stepper_system_is_a_flat_run(z_stack_order):
    """One plane moves nothing, so none of the stepper's reasons apply to it."""
    kwargs = stepper_kwargs(nz=1, z_axis_uses_encoder=True, z_reports_counter=False, z_stack_order=z_stack_order)
    assert ineligibility_reason(**eligible_kwargs(**kwargs)) is None


def test_the_first_stepper_reason_is_the_one_named():
    """The reasons come in one order, so the log names the same one every time."""
    kwargs = stepper_kwargs(
        z_axis_uses_encoder=True, z_reports_counter=False, z_stacking_config="FROM TOP", dz_usteps=0
    )
    assert "configured to report encoder position" in ineligibility_reason(**eligible_kwargs(**kwargs))
    kwargs = stepper_kwargs(z_reports_counter=False, z_stacking_config="FROM TOP", dz_usteps=0)
    assert "is reporting the Z encoder as position" in ineligibility_reason(**eligible_kwargs(**kwargs))
    kwargs = stepper_kwargs(z_stacking_config="FROM TOP", dz_um=-1.5, dz_usteps=0)
    assert "FROM TOP stepper stack" in ineligibility_reason(**eligible_kwargs(**kwargs))


@pytest.mark.parametrize(
    "overrides, fragment",
    [
        (dict(trigger_is_hardware=False), "hardware trigger"),
        # e.g. a PI focus stage or a Prior stage: the controller has no axis to step the stack along
        (dict(stack_axis=None), "not driven by the controller"),
        (stepper_kwargs(z_axis_uses_encoder=True), "configured to report encoder position"),
        (stepper_kwargs(z_reports_counter=False), "is reporting the Z encoder as position"),
        (stepper_kwargs(z_stacking_config="FROM TOP", dz_um=-1.5, dz_usteps=-16), "FROM TOP stepper stack"),
        # A downward step, on either motor sign: the direction rule is about physical travel, not the usteps' sign.
        (stepper_kwargs(dz_um=-1.5, dz_usteps=-16), "the z step is negative (-1.5000 um)"),
        (stepper_kwargs(dz_um=-1.5, dz_usteps=16), "the z step is negative (-1.5000 um)"),
        (stepper_kwargs(dz_um=0.04, dz_usteps=0), "below one microstep of the Z stepper (0.0938 um)"),
        (
            stepper_kwargs(channels=[plan(), plan(name="Fluorescence 638 nm Ex", source_code=13, z_offset_um=1.5)]),
            "z offset",
        ),
        (dict(global_reset_active=False), "global reset"),
        (dict(intensity_is_mcu_dac=False), "light source"),
        # e.g. an LDI with ldi_shutter_mode = PC: the controller's TTL pulses would gate nothing
        (dict(shutter_is_mcu_ttl=False), "TTL"),
        (dict(channels=[plan(name="BF LED matrix full", source_code=0)], camera_gains=[10.0]), "BF LED matrix full"),
        (dict(channels=[plan(name="Fluorescence 488 nm Ex RGB")], camera_gains=[10.0]), "RGB"),
        (dict(camera_gains=[10.0, 12.0]), "gain"),
        (dict(channels=[plan(), plan(name="Fluorescence 638 nm Ex", source_code=13, z_offset_um=1.5)]), "z offset"),
        (dict(burst_bytes=3_000_000_000), "memory"),
        # Three bursts can be in memory at once: one being handed to the save jobs, one waiting behind it
        # (the dispatcher queues one), and the one being acquired meanwhile.
        (dict(burst_bytes=1_200_000_000), "memory"),
        (dict(burst_bytes=700_000_000), "memory"),  # 2 x 700 MB fits the 2 GB budget; 3 x 700 MB does not
        (dict(channels=[], camera_gains=[]), "no channels"),
        # One program holds the whole block: at most 16 channels, and a u16 frame counter per run.
        (
            dict(channels=[plan(name=f"ch {i}", source_code=11) for i in range(17)], camera_gains=[10.0] * 17),
            "at most 16",
        ),
        (dict(nz=40_000), "at most 65535"),
        # A step below one DAC count (300 um / 65535 = 0.0046 um) truncates to no movement in the program.
        (dict(dz_um=0.004), "DAC count"),
        # An NL5 scan unit triggers the camera itself and takes its channel and laser power at every channel
        # switch; a burst does neither.
        (dict(nl5_configured=True), "NL5"),
        # The software path moves the emission filter at every channel switch; nothing moves it inside a burst.
        (
            dict(
                emission_filter_unit=WHEEL, channels=[plan(source_code=11, filter_position=1), plan(filter_position=2)]
            ),
            "emission filter",
        ),
    ],
)
def test_each_ineligibility_names_its_reason(overrides, fragment):
    reason = ineligibility_reason(**eligible_kwargs(**overrides))
    assert reason is not None and fragment in reason


def test_three_bursts_that_fit_the_budget_are_eligible():
    assert ineligibility_reason(**eligible_kwargs(burst_bytes=600_000_000, byte_budget=2_000_000_000)) is None


def test_no_byte_budget_means_no_memory_limit():
    assert ineligibility_reason(**eligible_kwargs(burst_bytes=10**12, byte_budget=None)) is None


def test_z_first_is_eligible():
    # Hongquan, 2026-11-01: Z FIRST runs as one single-channel burst per channel.
    assert ineligibility_reason(**eligible_kwargs(z_stack_order="Z FIRST")) is None


@pytest.mark.parametrize(
    "overrides",
    [
        dict(camera_gains=[10.0, 12.0]),
        dict(emission_filter_unit=WHEEL, channels=[plan(source_code=11, filter_position=1), plan(filter_position=2)]),
        dict(
            emission_filter_unit=XLIGHT,
            channels=[plan(source_code=11, filter_position=3, iris=(30.0, None)), plan(filter_position=3)],
        ),
    ],
)
def test_in_z_first_each_burst_is_one_channel_so_its_gain_filter_and_iris_are_its_own(overrides):
    # These are CHANNEL FIRST ineligibilities: a burst cannot change them between its frames. In
    # Z FIRST the host applies each channel's own settings before that channel's burst.
    assert ineligibility_reason(**eligible_kwargs(z_stack_order="CHANNEL FIRST", **overrides)) is not None
    assert ineligibility_reason(**eligible_kwargs(z_stack_order="Z FIRST", **overrides)) is None


def test_in_z_first_a_channel_z_offset_still_falls_back():
    channels = [plan(), plan(name="Fluorescence 638 nm Ex", source_code=13, z_offset_um=1.5)]
    reason = ineligibility_reason(**eligible_kwargs(z_stack_order="Z FIRST", channels=channels))
    assert reason is not None and "z offset" in reason


def test_channel_first_is_one_burst_with_every_channel():
    assert burst_plans("CHANNEL FIRST", 3) == [BurstPlan(channel_indices=(0, 1, 2))]


def test_z_first_is_one_single_channel_burst_per_channel():
    assert burst_plans("Z FIRST", 3) == [BurstPlan((0,)), BurstPlan((1,)), BurstPlan((2,))]


def test_a_single_channel_is_one_burst_in_either_order():
    assert burst_plans("CHANNEL FIRST", 1) == burst_plans("Z FIRST", 1) == [BurstPlan((0,))]


def test_the_emission_filter_reason_counts_the_positions_and_names_the_unit():
    channels = [
        plan(source_code=11, filter_position=1),
        plan(filter_position=2),
        plan(name="Fluorescence 638 nm Ex", source_code=13, filter_position=2),
    ]
    reason = ineligibility_reason(
        **eligible_kwargs(emission_filter_unit=WHEEL, channels=channels, camera_gains=[10.0] * 3)
    )
    assert reason == (
        "the channels need 2 emission filter positions and the sequencer cannot move the "
        "SQUID emission filter wheel inside a burst"
    )


def test_channels_sharing_one_emission_filter_position_are_eligible():
    channels = [plan(source_code=11, filter_position=3), plan(filter_position=3)]
    assert ineligibility_reason(**eligible_kwargs(emission_filter_unit=WHEEL, channels=channels)) is None


def test_a_channel_without_a_filter_position_does_not_count():
    # The software path leaves the wheel where it is for such a channel, so it asks for no move either.
    channels = [plan(source_code=11, filter_position=None), plan(filter_position=3)]
    assert ineligibility_reason(**eligible_kwargs(emission_filter_unit=WHEEL, channels=channels)) is None


def test_without_an_emission_filter_unit_the_positions_are_not_compared():
    # No unit is configured (or auto filter switching is off): the software path would not move anything.
    channels = [plan(source_code=11, filter_position=1), plan(filter_position=2)]
    assert ineligibility_reason(**eligible_kwargs(emission_filter_unit=None, channels=channels)) is None


def test_differing_xlight_iris_values_are_ineligible():
    # The X-Light's iris values are applied per channel too (a channel without its own gets the default).
    channels = [plan(source_code=11, filter_position=3, iris=(30.0, None)), plan(filter_position=3)]
    reason = ineligibility_reason(**eligible_kwargs(emission_filter_unit=XLIGHT, channels=channels))
    assert reason is not None and "iris" in reason and "XLight" in reason


def test_iris_values_do_not_matter_on_a_unit_that_does_not_apply_them():
    channels = [plan(source_code=11, filter_position=3, iris=(30.0, None)), plan(filter_position=3)]
    assert ineligibility_reason(**eligible_kwargs(emission_filter_unit=WHEEL, channels=channels)) is None


def test_old_firmware_is_not_an_ineligibility_but_an_error():
    # Old firmware answers the sequencer opcodes with SUCCESS and does nothing. Quietly falling
    # back would hide that the user asked for a feature the controller cannot deliver.
    with pytest.raises(RuntimeError, match="firmware"):
        ineligibility_reason(**eligible_kwargs(firmware_supports_sequencer=False))


def test_gating_on_a_ready_line_the_camera_does_not_drive_is_an_error():
    # Without CAMERA_TRIGGER_READY_OUTPUT the ToupCam driver never configures its ready output in
    # LEVEL mode and the Hamamatsu's is whatever it last was: the controller would gate on noise.
    with pytest.raises(RuntimeError, match="CAMERA_TRIGGER_READY_OUTPUT"):
        ineligibility_reason(**eligible_kwargs(use_ready_line=True, camera_drives_ready_line=False))


def test_gating_on_a_ready_line_the_camera_drives_is_eligible():
    assert ineligibility_reason(**eligible_kwargs(use_ready_line=True, camera_drives_ready_line=True)) is None


# --- the camera record ---------------------------------------------------------------------------


def test_the_ready_line_is_active_low():
    # The controller's ready input is pulled UP on the board (~4.7 k to 3.3 V, measured): an
    # unplugged cable reads HIGH, so HIGH has to mean NOT ready or the run would trigger blind.
    record = camera_record(use_ready_line=True, strobe_delay_ms=0.3, readout_ms=25.0)
    assert record.ready_line == 0
    assert record.ready_active_high is False


def test_without_the_ready_line_the_camera_record_uses_the_timing_model():
    record = camera_record(use_ready_line=False, strobe_delay_ms=0.3, readout_ms=25.0)
    assert record.ready_line == NONE_ID
    assert (record.strobe_delay_us, record.readout_time_us) == (300, 25_000)
    assert record.trigger_mode == TriggerMode.LEVEL and record.readout_overlap_safe is True


# --- a finished burst is saved only if it is provably complete and in order ----------------------


def status(state=SeqState.DONE, error=SeqError.NONE, detail=0, frames_fired=20):
    return SequencerStatus(state=state, error=error, detail=detail, frames_fired=frames_fired)


def test_a_complete_in_order_burst_passes():
    assert burst_failure_reason(status(), expected=20, received=20, first_gap=None) is None


@pytest.mark.parametrize(
    "kwargs, fragment",
    [
        (dict(status=None, expected=20, received=20, first_gap=None), "no sequencer status"),
        (
            dict(
                status=status(state=SeqState.FAILED, error=SeqError.WAIT_TIMEOUT),
                expected=20,
                received=3,
                first_gap=None,
            ),
            "WAIT_TIMEOUT",
        ),
        # TURN_OFF_ALL_PORTS / watchdog: the command may COMPLETE, only the status says it failed
        (
            dict(
                status=status(state=SeqState.FAILED, error=SeqError.HOST_ABORT),
                expected=20,
                received=20,
                first_gap=None,
            ),
            "HOST_ABORT",
        ),
        (
            dict(status=status(error=SeqError.CANCELED, frames_fired=7), expected=20, received=7, first_gap=None),
            "CANCELED",
        ),
        # The controller's error names say WHAT; for the ones a user can act on, the reason says what to check.
        (
            dict(
                status=status(state=SeqState.FAILED, error=SeqError.READY_LINE_STUCK, detail=0, frames_fired=1),
                expected=20,
                received=1,
                first_gap=None,
            ),
            "never went busy",
        ),
        (
            dict(
                status=status(state=SeqState.FAILED, error=SeqError.WAIT_TIMEOUT, frames_fired=0),
                expected=20,
                received=0,
                first_gap=None,
            ),
            "never became ready",
        ),
        (
            dict(
                status=status(state=SeqState.FAILED, error=SeqError.INTERLOCK_OPEN, frames_fired=0),
                expected=20,
                received=0,
                first_gap=None,
            ),
            "laser interlock",
        ),
        (dict(status=status(frames_fired=19), expected=20, received=19, first_gap=None), "fired 19"),
        (dict(status=status(), expected=20, received=19, first_gap=None), "received 19"),
        (dict(status=status(), expected=20, received=20, first_gap=(104, 105)), "frame id"),
    ],
)
def test_each_burst_failure_names_its_reason(kwargs, fragment):
    reason = burst_failure_reason(**kwargs)
    assert reason is not None and fragment in reason


# --- O1 (Hongquan, 2026-09-20): "Retry the FOV once, sequenced." then: "after a failed retry,
# retry again. if it still failed, pause or fail the acquisition (depending on what's supported
# now) and ask the user to intervene" -------------------------------------------------------------


def test_a_failed_burst_is_retried_twice_then_the_user_is_asked_to_intervene():
    assert MAX_ATTEMPTS_PER_FOV == 3
    assert outcome_after_failed_burst(attempt=1) == BurstOutcome.RETRY
    assert outcome_after_failed_burst(attempt=2) == BurstOutcome.RETRY
    assert outcome_after_failed_burst(attempt=3) == BurstOutcome.ASK_USER


def test_the_intervention_message_says_where_why_and_what_to_check():
    message = intervention_message(
        region_id="B4", fov=7, attempts=3, last_reason="the camera delivered only 5 of 6 frames"
    )
    assert "B4" in message and "7" in message and "3 times" in message
    assert "the camera delivered only 5 of 6 frames" in message
    assert "Nothing from the failed bursts was saved" in message
    assert "restart the acquisition" in message  # pausing is not supported yet, so the run is stopped


# --- the opt-in lives in Preferences, off by default --------------------------------------------


def test_settings_default_off():
    import control._def

    assert control._def.USE_HARDWARE_SEQUENCED_ACQUISITION is False
    assert control._def.SEQUENCER_USE_CAMERA_READY_LINE is False
    assert (
        control._def.SEQUENCER_ILLUMINATION_LEAD_US == 0
    )  # until the bench has measured the value that closes the gap


def test_preferences_dialog_round_trips_the_sequencer_settings(qtbot, tmp_path, monkeypatch):
    from configparser import ConfigParser

    import control._def
    import control.widgets

    config = ConfigParser()
    config.add_section("GENERAL")
    config_path = tmp_path / "configuration_test.ini"
    monkeypatch.setattr(control._def, "USE_HARDWARE_SEQUENCED_ACQUISITION", False)
    monkeypatch.setattr(control._def, "SEQUENCER_USE_CAMERA_READY_LINE", False)

    dialog = control.widgets.PreferencesDialog(config, str(config_path))
    qtbot.addWidget(dialog)
    assert dialog.hardware_sequenced_acquisition_checkbox.isChecked() is False
    assert dialog.sequencer_camera_ready_line_checkbox.isChecked() is False

    dialog.hardware_sequenced_acquisition_checkbox.setChecked(True)
    dialog.sequencer_camera_ready_line_checkbox.setChecked(True)
    assert dialog._apply_settings() is True
    assert config.get("GENERAL", "use_hardware_sequenced_acquisition") == "true"
    assert config.get("GENERAL", "sequencer_use_camera_ready_line") == "true"

    reopened = control.widgets.PreferencesDialog(config, str(config_path))
    qtbot.addWidget(reopened)
    assert reopened.hardware_sequenced_acquisition_checkbox.isChecked() is True
    assert reopened.sequencer_camera_ready_line_checkbox.isChecked() is True
