import threading
import time
from pathlib import Path
from typing import Callable, List, Optional, Protocol

import imageio
import numpy as np

import control._def
from control.core.config import ConfigRepository
from control.core.contrast_manager import ContrastManager
from control.core.live_controller import LiveController
from control.core.objective_store import ObjectiveStore
from control.core.stream_handler import StreamHandler, StreamHandlerFunctions, NoOpStreamHandlerFunctions
from control.rcm_scan_trigger import ConfocalScanFailedError, RcmScanTrigger

from control.lighting import (
    LightSourceType,
    IntensityControlMode,
    ShutterControlMode,
    IlluminationController,
    external_light_source,
)
from control.microcontroller import MCU_PINS, Microcontroller, SimSerial
from control.piezo import PiezoStage
from control.serial_peripherals import SciMicroscopyLEDArray
from control.startup_homing import (
    StageHomingInProgressError,
    StageHomingRefused,
    StartupHoming,
    StartupHomingDeclined,
    require_objective_lowered,
    startup_needs_objective_prompt,
    ObjectiveNotLoweredError,
)
from squid.abc import CameraAcquisitionMode, AbstractCamera, AbstractStage, AbstractFilterWheelController
from squid.camera.simulated_focus_camera import SimulatedFocusCamera
from squid.stage.cephla import CephlaStage
from squid.stage.prior import PriorStage
from squid.stage.reservation import StageMotionHold, StageMotionRefused, StageMotionReservation
import control.celesta
import control.illumination_andor
import control.illumination_versalase
import control.laser_engine_v2 as laser_engine_v2
import control.laser_engine_v2_sim as laser_engine_v2_sim
import control.microcontroller
import control.serial_peripherals as serial_peripherals
import control.squid_laser_engine as squid_laser_engine
import squid.camera.utils
import squid.config
import squid.filter_wheel_controller.utils
import squid.laser_af_optics as laser_af_optics
import squid.logging
import squid.stage.cephla
import squid.stage.lift
import squid.stage.pi
import squid.stage.utils
import squid.stage.utils

_log = squid.logging.get_logger(__name__)

if control._def.USE_XERYON:
    from control.objective_changer_2_pos_controller import (
        ObjectiveChanger2PosController,
        ObjectiveChanger2PosController_Simulation,
    )
else:
    ObjectiveChanger2PosController = None

if control._def.USE_OBJECTIVE_TURRET:
    from control.objective_turret_controller import (
        ObjectiveTurret4PosController,
        ObjectiveTurret4PosControllerSimulation,
    )
else:
    ObjectiveTurret4PosController = None


class ObjectiveChangerProtocol(Protocol):
    """Methods shared by both Xeryon and turret controllers. Controller-specific
    methods (`setSpeed`, `clear_alarm`, …) are accessed via attribute lookup."""

    def home(self) -> None: ...
    def move_to_objective(self, objective_name: str) -> None: ...
    def close(self) -> None: ...


if control._def.RUN_FLUIDICS:
    from control.fluidics_system import FluidicsService
else:
    FluidicsService = None

if control._def.ENABLE_NL5:
    import control.NL5 as NL5
else:
    NL5 = None


# How often a homing claim whose operation ended with the stage not reported stopped asks the stage again.
STAGE_STOP_POLL_S = 0.2
# How long a claim's release waits for a fresh stop report before it says the stage still moves: the operation's last
# command may have gone out unawaited (CephlaStage.set_limits does not wait), its echo still in flight. Asked every
# STAGE_STOP_GRACE_POLL_S meanwhile.
STAGE_STOP_GRACE_S = 2 * STAGE_STOP_POLL_S
STAGE_STOP_GRACE_POLL_S = 0.01

# What a homing claim holds the stage-motion reservation as (Microscope.stage_motion)
STAGE_HOMING = "the stage is homing"
# ...and what any owner's hold becomes after a move of its raised (a timeout, say): the command was sent, and the stage
# may still be moving until the controller reports it stopped (Microscope.release_stage_motion_when_stopped)
STAGE_UNSETTLED = "a move failed and the stage has not reported it stopped"


class StageHomingClaim:
    """One homing operation's hold on the stage (Microscope.claim_stage_homing).

    While it is held the Microscope refuses other motion and live stays paused until the release resumes it. It is
    released only once the stage reports that it stopped (AbstractStage.reports_stopped): a timeout, an exception, a
    host-side abort, a stale status or a lost link keep it held.
    """

    def __init__(self, microscope: "Microscope", operation: str, hold: StageMotionHold):
        self._microscope = microscope
        self.operation = operation
        self.hold = hold  # the stage-motion reservation, given back with the claim
        self.was_live = False  # set by claim_stage_homing
        self._lock = threading.Lock()
        self._released = False
        self._releasing = False  # a release_when_stopped call owns the release

    @property
    def released(self) -> bool:
        """True once the stage reported it stopped and the claim was released (or is being released)."""
        return self._released

    def release_when_stopped(self, refusal: Optional[str] = None) -> None:
        """Release once the stage reports it stopped: before returning if it does within STAGE_STOP_GRACE_S, else
        from a watcher thread whenever it does. Idempotent.

        refusal: why the operation was refused before it moved anything, when it was (e.g. "the stage is still
        moving"). The stage's motion is expected then: no grace wait, and the wait for the stop is logged at INFO.
        Otherwise a stage that has not reported stopped after the grace is logged as an ERROR.
        """
        with self._lock:
            if self._released or self._releasing:
                return
            self._releasing = True
        if refusal is None:
            stopped = self._stage_reports_stopped_within(STAGE_STOP_GRACE_S)
        else:
            stopped = self._microscope._stage_reports_stopped()
        if stopped:
            self._release()
            return
        if refusal is None:
            _log.error(
                "Homing ended without the controller reporting the stage stopped: motion stays refused until it does"
            )
        else:
            _log.info(f"{self.operation} refused ({refusal}): motion stays refused until the stage reports stopped")
        threading.Thread(target=self._release_once_stopped, daemon=True, name="stage-homing-release").start()

    def _stage_reports_stopped_within(self, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        closed = self._microscope._closed_event
        while not self._microscope._stage_reports_stopped():
            if time.monotonic() >= deadline or closed.wait(STAGE_STOP_GRACE_POLL_S):
                return False
        return True

    def _release_once_stopped(self) -> None:
        closed = self._microscope._closed_event
        # No time limit: a stage that never reports stopped keeps motion refused. Ends early if the microscope closes.
        while not closed.wait(STAGE_STOP_POLL_S):
            if self._microscope._stage_reports_stopped():
                self._release()
                return

    def _release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
        self._microscope._end_stage_homing(self)


def _should_simulate(global_simulated: bool, component_override: bool) -> bool:
    """Determine if a component should be simulated.

    Args:
        global_simulated: The global --simulation flag value.
        component_override: Per-component override from control._def.SIMULATE_*.
            True = simulate this component
            False = use real hardware (default)

    Returns:
        True if the component should be simulated, False otherwise.

    Behavior:
        - With --simulation flag: ALL components are simulated (per-component settings ignored)
        - Without --simulation flag: per-component settings apply
    """
    if global_simulated:
        return True  # --simulation flag: all components simulated
    # No --simulation flag: per-component settings apply
    return bool(component_override)


def _home_filter_wheels(wheel, index):
    """Home one wheel (or all, index None) without letting a failure abort the start-up: the wheel controller
    marks a wheel whose home failed as position-unknown, so it is homed again before its next use, and the
    operator can re-home from the GUI. The rest of the microscope comes up regardless."""
    try:
        if index is None:
            wheel.home()  # the call shape every controller has always seen
        else:
            wheel.home(index)
    except Exception:
        _log.error(
            "Filter wheel homing failed during startup; continuing with the filter wheel position unknown. "
            "Re-home from the GUI before relying on filter selection.",
            exc_info=True,
        )


def _z_is_simulated(simulated: bool) -> bool:
    """Whether nothing that laser autofocus can move is real. The controller drives the objective piezo, and the
    stage's z unless another stage has it."""
    if not _should_simulate(simulated, control._def.SIMULATE_MICROCONTROLLER):
        return False
    if control._def.USE_PI_FOCUS_STAGE:
        return _should_simulate(simulated, control._def.SIMULATE_PI_FOCUS_STAGE)
    return not control._def.USE_PRIOR_STAGE  # there is no simulated one


class MicroscopeAddons:
    @staticmethod
    def build_from_global_config(
        stage: AbstractStage, micro: Optional[Microcontroller], simulated: bool = False, skip_init: bool = False
    ) -> "MicroscopeAddons":
        # Per-component simulation settings
        spinning_disk_simulated = _should_simulate(simulated, control._def.SIMULATE_SPINNING_DISK)
        filter_wheel_simulated = _should_simulate(simulated, control._def.SIMULATE_FILTER_WHEEL)
        objective_changer_simulated = _should_simulate(simulated, control._def.SIMULATE_OBJECTIVE_CHANGER)
        laser_af_camera_simulated = _should_simulate(simulated, control._def.SIMULATE_LASER_AF_CAMERA)
        fluidics_simulated = _should_simulate(simulated, control._def.SIMULATE_FLUIDICS)

        xlight = None
        if control._def.ENABLE_SPINNING_DISK_CONFOCAL and not control._def.USE_DRAGONFLY:
            # TODO: For user compatibility, when ENABLE_SPINNING_DISK_CONFOCAL is True, we use XLight/Cicero on default.
            # This needs to be changed when we figure out better machine configuration structure.
            xlight = (
                serial_peripherals.XLight(
                    control._def.XLIGHT_SERIAL_NUMBER,
                    control._def.XLIGHT_SLEEP_TIME_FOR_WHEEL,
                )
                if not spinning_disk_simulated
                else serial_peripherals.XLight_Simulation()
            )

        dragonfly = None
        if control._def.ENABLE_SPINNING_DISK_CONFOCAL and control._def.USE_DRAGONFLY:
            dragonfly = (
                serial_peripherals.Dragonfly(SN=control._def.DRAGONFLY_SERIAL_NUMBER)
                if not spinning_disk_simulated
                else serial_peripherals.Dragonfly_Simulation()
            )

        nl5 = None
        if control._def.ENABLE_NL5:
            nl5 = NL5.NL5() if not simulated else NL5.NL5_Simulation()

        cellx = None
        if control._def.ENABLE_CELLX:
            cellx = (
                serial_peripherals.CellX(control._def.CELLX_SN)
                if not simulated
                else serial_peripherals.CellX_Simulation()
            )

        emission_filter_wheel = None
        fw_config = squid.config.get_filter_wheel_config()
        if fw_config:
            emission_filter_wheel = squid.filter_wheel_controller.utils.get_filter_wheel_controller(
                fw_config, microcontroller=micro, simulated=filter_wheel_simulated, skip_init=skip_init
            )

        objective_changer = None
        if control._def.USE_XERYON:
            objective_changer = (
                ObjectiveChanger2PosController(sn=control._def.XERYON_SERIAL_NUMBER, stage=stage)
                if not objective_changer_simulated
                else ObjectiveChanger2PosController_Simulation(sn=control._def.XERYON_SERIAL_NUMBER, stage=stage)
            )
        elif control._def.USE_OBJECTIVE_TURRET:
            turret_kwargs = dict(
                serial_number=control._def.OBJECTIVE_TURRET_SERIAL_NUMBER,
                slave_id=control._def.OBJECTIVE_TURRET_SLAVE_ID,
                baudrate=control._def.OBJECTIVE_TURRET_BAUDRATE,
                positions=control._def.OBJECTIVE_TURRET_POSITIONS,
                offset_pulses=control._def.OBJECTIVE_TURRET_OFFSET_PULSES,
                backlash_deg=control._def.OBJECTIVE_TURRET_BACKLASH_DEG,
                direction_inverted=control._def.OBJECTIVE_TURRET_DIRECTION_INVERTED,
                di_invert=control._def.OBJECTIVE_TURRET_DI_INVERT,
                stage=stage,
            )
            objective_changer = (
                ObjectiveTurret4PosController(**turret_kwargs)
                if not objective_changer_simulated
                else ObjectiveTurret4PosControllerSimulation(**turret_kwargs)
            )

        camera_focus = None
        if control._def.SUPPORT_LASER_AUTOFOCUS:
            if laser_af_camera_simulated:
                # dark until the microscope connects it (Microscope._connect_simulated_focus_camera)
                camera_focus = SimulatedFocusCamera(squid.config.get_autofocus_camera_config())
            else:
                camera_focus = squid.camera.utils.get_camera(
                    squid.config.get_autofocus_camera_config(), simulated=False
                )

        fluidics = None
        if control._def.RUN_FLUIDICS:
            # Uninitialized on purpose: the Fluidics tab's Initialize button loads the config and brings the
            # system up (blocking, off the GUI thread). See control/fluidics_system.py.
            fluidics = FluidicsService(
                default_config_path=control._def.FLUIDICS_CONFIG_PATH, simulated=fluidics_simulated
            )

        piezo_stage = None
        if control._def.HAS_OBJECTIVE_PIEZO:
            if not micro:
                raise ValueError("Cannot create PiezoStage without a Microcontroller.")
            piezo_stage = PiezoStage(
                microcontroller=micro,
                config={
                    "OBJECTIVE_PIEZO_HOME_UM": control._def.OBJECTIVE_PIEZO_HOME_UM,
                    "OBJECTIVE_PIEZO_RANGE_UM": control._def.OBJECTIVE_PIEZO_RANGE_UM,
                    "OBJECTIVE_PIEZO_CONTROL_VOLTAGE_RANGE": control._def.OBJECTIVE_PIEZO_CONTROL_VOLTAGE_RANGE,
                    "OBJECTIVE_PIEZO_FLIP_DIR": control._def.OBJECTIVE_PIEZO_FLIP_DIR,
                },
            )

        sci_microscopy_led_array = None
        if control._def.SUPPORT_SCIMICROSCOPY_LED_ARRAY:
            # to do: add error handling
            sci_microscopy_led_array = serial_peripherals.SciMicroscopyLEDArray(
                control._def.SCIMICROSCOPY_LED_ARRAY_SN,
                control._def.SCIMICROSCOPY_LED_ARRAY_DISTANCE,
                control._def.SCIMICROSCOPY_LED_ARRAY_TURN_ON_DELAY,
            )
            sci_microscopy_led_array.set_NA(control._def.SCIMICROSCOPY_LED_ARRAY_DEFAULT_NA)

        laser_engine = None
        if control._def.LASER_ENGINE == "v1":
            laser_engine = (
                squid_laser_engine.SquidLaserEngine(sn=control._def.LASER_ENGINE_SN)
                if not simulated
                else squid_laser_engine.SquidLaserEngine_Simulation()
            )
        if control._def.LASER_ENGINE == "v2":
            options = laser_engine_v2.options_from_cache()  # the 560 settings last set in the Laser Engine tab
            line_max = laser_engine_v2.parse_line_max(control._def.LASER_ENGINE_LINE_MAX)
            laser_engine = (
                laser_engine_v2.build_from_config(sn=control._def.LASER_ENGINE_SN, options=options, line_max=line_max)
                if not simulated
                else laser_engine_v2_sim.build_simulated_engine(options=options, line_max=line_max)
            )

        return MicroscopeAddons(
            xlight,
            dragonfly,
            nl5,
            cellx,
            emission_filter_wheel,
            objective_changer,
            camera_focus,
            fluidics,
            piezo_stage,
            sci_microscopy_led_array,
            squid_laser_engine=laser_engine,
        )

    def __init__(
        self,
        xlight: Optional[serial_peripherals.XLight] = None,
        dragonfly: Optional[serial_peripherals.Dragonfly] = None,
        nl5: Optional[NL5] = None,
        cellx: Optional[serial_peripherals.CellX] = None,
        emission_filter_wheel: Optional[AbstractFilterWheelController] = None,
        objective_changer: Optional[ObjectiveChangerProtocol] = None,
        camera_focus: Optional[AbstractCamera] = None,
        fluidics: Optional["FluidicsService"] = None,
        piezo_stage: Optional[PiezoStage] = None,
        sci_microscopy_led_array: Optional[SciMicroscopyLEDArray] = None,
        squid_laser_engine: Optional["squid_laser_engine.SquidLaserEngineBase"] = None,
    ):
        self.xlight: Optional[serial_peripherals.XLight] = xlight
        self.dragonfly: Optional[serial_peripherals.Dragonfly] = dragonfly
        self.nl5: Optional[NL5] = nl5
        self.cellx: Optional[serial_peripherals.CellX] = cellx
        self.emission_filter_wheel = emission_filter_wheel
        self.objective_changer = objective_changer
        self.camera_focus: Optional[AbstractCamera] = camera_focus
        self.fluidics: Optional["FluidicsService"] = fluidics
        self.piezo_stage = piezo_stage
        self.sci_microscopy_led_array = sci_microscopy_led_array
        self.squid_laser_engine = squid_laser_engine

    def prepare_for_use(self, skip_init: bool = False, piezo_um: Optional[float] = None):
        """
        Prepare all the addon hardware for immediate use.

        Args:
            skip_init: If True, skip homing operations (e.g., during restart).
            piezo_um: Where the controller reports the objective piezo is (a warm start): it stays there instead of
                homing.
        """
        if self.emission_filter_wheel:
            fw_config = squid.config.get_filter_wheel_config()
            self.emission_filter_wheel.initialize(fw_config.indices)
            # A restart skips homing so the system stays on the same channel. That holds per wheel, for a wheel
            # whose position is known - read back from the hardware, or restored from the previous process's
            # record. A wheel that cannot say where it is gets homed (slot 1 for certain beats an unknown slot),
            # and ONLY that wheel: homing the others would throw away the channel they were restored on.
            if not skip_init:
                _home_filter_wheels(self.emission_filter_wheel, None)  # every configured wheel, as always
            else:
                for wheel_index in fw_config.indices:
                    if not self.emission_filter_wheel.position_is_known(wheel_index):
                        _home_filter_wheels(self.emission_filter_wheel, wheel_index)
        if self.piezo_stage and not skip_init:
            if piezo_um is None:
                self.piezo_stage.home()
            else:
                self.piezo_stage.adopt_position(piezo_um)
        if self.squid_laser_engine:
            # start() may raise if the USB device is missing — intentional hard fail
            # when a laser engine is configured so we don't silently disable it.
            self.squid_laser_engine.start()
            self.squid_laser_engine.on_startup()  # v1: wake all (TEC warm-up); v2: TECs on, arm, bring every line up


class LowLevelDrivers:
    @staticmethod
    def build_from_global_config(simulated: bool = False, skip_init: bool = False) -> "LowLevelDrivers":
        # Per-component simulation for microcontroller
        mcu_simulated = _should_simulate(simulated, control._def.SIMULATE_MICROCONTROLLER)

        micro_serial_device = (
            control.microcontroller.get_microcontroller_serial_device(
                version=control._def.CONTROLLER_VERSION, sn=control._def.CONTROLLER_SN
            )
            if not mcu_simulated
            else control.microcontroller.get_microcontroller_serial_device(simulated=True)
        )
        # Skip MCU reset/initialize when restarting (hardware already configured)
        micro = control.microcontroller.Microcontroller(
            serial_device=micro_serial_device,
            reset_and_initialize=not skip_init,
        )

        return LowLevelDrivers(microcontroller=micro, sim_serial=micro_serial_device if mcu_simulated else None)

    def __init__(self, microcontroller: Optional[Microcontroller] = None, sim_serial: Optional[SimSerial] = None):
        self.microcontroller: Optional[Microcontroller] = microcontroller
        self.sim_serial: Optional[SimSerial] = sim_serial  # what a simulated microcontroller talks to, else None

    def prepare_for_use(self, skip_init: bool = False):
        # Note: Currently no homing operations here, but accepting skip_init for API consistency
        if self.microcontroller and control._def.HAS_OBJECTIVE_PIEZO:
            # Configure DAC gains for objective piezo
            control._def.OUTPUT_GAINS.CHANNEL7_GAIN = control._def.OBJECTIVE_PIEZO_CONTROL_VOLTAGE_RANGE == 5
            div = 1 if control._def.OUTPUT_GAINS.REFDIV else 0
            gains = sum(getattr(control._def.OUTPUT_GAINS, f"CHANNEL{i}_GAIN") << i for i in range(8))
            self.microcontroller.configure_dac80508_refdiv_and_gain(div, gains)


class Microscope:
    @staticmethod
    def build_from_global_config(
        simulated: bool = False,
        skip_init: bool = False,
        confirm_objective_lowered: Optional[Callable[[bool], bool]] = None,
    ) -> "Microscope":
        low_level_devices = LowLevelDrivers.build_from_global_config(simulated, skip_init=skip_init)

        # Per-component simulation for camera
        camera_simulated = _should_simulate(simulated, control._def.SIMULATE_CAMERA)

        stage_config = squid.config.get_stage_config()
        if control._def.USE_PRIOR_STAGE:
            stage = PriorStage(
                sn=control._def.PRIOR_STAGE_SN,
                stage_config=stage_config,
                use_encoders=control._def.PRIOR_STAGE_USE_ENCODERS,
                max_speed=control._def.PRIOR_STAGE_MAX_SPEED,
                acceleration=control._def.PRIOR_STAGE_ACCELERATION,
                max_speed_limit=control._def.PRIOR_STAGE_MAX_SPEED_LIMIT,
                acceleration_limit=control._def.PRIOR_STAGE_ACCELERATION_LIMIT,
            )
        else:
            if low_level_devices.microcontroller is None:
                raise ValueError("For a cephla stage microscope, you must provide a microcontroller.")
            stage = CephlaStage(low_level_devices.microcontroller, stage_config)

        if control._def.USE_PI_FOCUS_STAGE:
            pi_simulated = _should_simulate(simulated, control._def.SIMULATE_PI_FOCUS_STAGE)
            # Normalise SN to a string (the config reader may coerce an all-digit serial to int);
            # treat only "" / None as "unset" so a numeric serial of 0 is not lost.
            pi_sn = control._def.PI_FOCUS_STAGE_SN
            pi_sn = str(pi_sn) if pi_sn not in (None, "") else None
            z_stage = squid.stage.pi.connect_pi_focus_stage(
                simulated=pi_simulated,
                serialnum=pi_sn,
                serial_port=control._def.PI_FOCUS_SERIAL_PORT or None,
                baudrate=control._def.PI_FOCUS_BAUDRATE,
                axis=control._def.PI_FOCUS_AXIS,
                reference=control._def.PI_FOCUS_REFERENCE_ON_STARTUP and not skip_init,
                velocity_mm_s=control._def.PI_FOCUS_VELOCITY_MM_S or None,
                home_mm=control._def.OBJECTIVE_RETRACTED_POS_MM,
                invert_z=control._def.PI_FOCUS_INVERT_Z,
                home_to_positive_limit=control._def.PI_FOCUS_HOME_TO_POSITIVE_LIMIT,
                z_travel_mm=control._def.PI_FOCUS_Z_TRAVEL_MM,
                on_target_tolerance=(
                    (
                        control._def.PI_FOCUS_ON_TARGET_TOL_MIN_UM / 1000.0,
                        control._def.PI_FOCUS_ON_TARGET_TOL_MAX_UM / 1000.0,
                        control._def.PI_FOCUS_ON_TARGET_TOL_STEP_FRACTION,
                    )
                    if control._def.PI_FOCUS_ON_TARGET_TOL_MIN_UM
                    else None
                ),
                sub_window_settle_s=control._def.PI_FOCUS_SUB_WINDOW_SETTLE_MS / 1000.0,
                stage_config=stage_config,
                profile_state_path=control._def.PI_FOCUS_PROFILE_STATE_PATH,
            )
            lift = None
            if control._def.USE_Z_LIFT_STAGE:
                if control._def.USE_PRIOR_STAGE:
                    raise ValueError("USE_Z_LIFT_STAGE needs the Cephla stage: the lift is its Z stepper.")
                lift = squid.stage.lift.LiftStage(
                    low_level_devices.microcontroller,
                    stage_config.Z_AXIS,
                    min_mm=control._def.Z_LIFT_MIN_MM,
                    max_mm=control._def.Z_LIFT_MAX_MM,
                    lowered_mm=control._def.Z_LIFT_LOWERED_MM,
                )
            stage = squid.stage.pi.CombinedStage(xy_stage=stage, z_stage=z_stage, stage_config=stage_config, lift=lift)
        elif control._def.USE_Z_LIFT_STAGE:
            raise ValueError("USE_Z_LIFT_STAGE needs USE_PI_FOCUS_STAGE: the V-308 is the focus Z on a lift system.")

        addons = MicroscopeAddons.build_from_global_config(
            stage, low_level_devices.microcontroller, simulated=simulated, skip_init=skip_init
        )

        cam_trigger_log = squid.logging.get_logger("camera hw functions")

        def rearm_camera_after_stalled_scan():
            # The camera stopped signalling ready to the confocal unit. Re-applying hardware trigger mode
            # (stop streaming, set the trigger, start streaming) re-arms it, as toggling the trigger mode did.
            # Runs on the triggering thread inside send_trigger(), which holds the camera's (reentrant)
            # trigger lock, so the check and the set are not interleaved with another thread's mode change.
            try:
                if camera.get_acquisition_mode() == CameraAcquisitionMode.HARDWARE_TRIGGER:
                    camera.set_acquisition_mode(CameraAcquisitionMode.HARDWARE_TRIGGER)
                    cam_trigger_log.warning("Re-armed the camera's hardware trigger after a stalled confocal scan")
            except Exception as e:
                cam_trigger_log.error(f"Could not re-arm the camera after a stalled confocal scan: {e}")

        rcm_scan_trigger = RcmScanTrigger(
            control._def.NL5_TRIGGER_TIMEOUT_S,
            rearm=rearm_camera_after_stalled_scan,
            frame_id=lambda: camera.get_frame_id(),
        )

        def acquisition_camera_hw_trigger_fn(illumination_time: Optional[float]) -> bool:
            # NOTE(imo): If this succeeds, it means we sent the request,
            # but we didn't necessarily get confirmation of success.
            if addons.nl5 and control._def.NL5_USE_DOUT:
                # The confocal unit triggers the camera; a scan it cannot finish is aborted, not waited on.
                # The timeout scales with the whole frame time (exposure plus readout), not just the exposure.
                frame_time_ms = max(illumination_time or 0.0, camera.get_total_frame_time())
                if not rcm_scan_trigger.trigger(addons.nl5, frame_time_ms / 1000.0):
                    raise ConfocalScanFailedError(
                        "The confocal scan stalled and re-arming the camera did not recover it "
                        "(or an earlier aborted scan is still stuck)"
                    )
                return True
            else:
                illumination_time_us = 1000.0 * illumination_time if illumination_time else 0
                cam_trigger_log.debug(
                    f"Sending hw trigger with illumination_time={illumination_time_us if illumination_time else None} [us]"
                )
                low_level_devices.microcontroller.send_hardware_trigger(
                    illumination_time is not None, illumination_time_us
                )
            return True

        def acquisition_camera_hw_strobe_delay_fn(strobe_delay_ms: float) -> bool:
            strobe_delay_us = int(1000 * strobe_delay_ms)
            cam_trigger_log.debug(f"Setting microcontroller strobe delay to {strobe_delay_us} [us]")
            low_level_devices.microcontroller.set_strobe_delay_us(strobe_delay_us)
            low_level_devices.microcontroller.wait_till_operation_is_completed()

            return True

        camera = squid.camera.utils.get_camera(
            config=squid.config.get_camera_config(),
            simulated=camera_simulated,
            hw_trigger_fn=acquisition_camera_hw_trigger_fn,
            hw_set_strobe_delay_ms_fn=acquisition_camera_hw_strobe_delay_fn,
        )

        light_source = external_light_source(simulated)  # the tool's guard asks the same question
        if light_source == LightSourceType.LDI:
            ldi = serial_peripherals.LDI()

            illumination_controller = IlluminationController(
                low_level_devices.microcontroller, ldi.intensity_mode, ldi.shutter_mode, LightSourceType.LDI, ldi
            )
        elif light_source == LightSourceType.CELESTA:
            celesta = control.celesta.CELESTA()
            illumination_controller = IlluminationController(
                low_level_devices.microcontroller,
                IntensityControlMode.Software,
                ShutterControlMode.TTL,
                LightSourceType.CELESTA,
                celesta,
            )
        elif light_source == LightSourceType.AndorLaser:
            andor_laser = control.illumination_andor.AndorLaser(
                control._def.ANDOR_LASER_VID,
                control._def.ANDOR_LASER_PID,
                active_blanking=control._def.USE_ANDOR_ACTIVE_BLANKING,
            )
            illumination_controller = IlluminationController(
                low_level_devices.microcontroller,
                IntensityControlMode.Software,
                ShutterControlMode.TTL,
                LightSourceType.AndorLaser,
                andor_laser,
            )
        elif light_source == LightSourceType.VersaLase:
            if control._def.VORTRAN_SHUTTER_CONTROL_MODE == "TTL":
                shutter_mode = ShutterControlMode.TTL
            elif control._def.VORTRAN_SHUTTER_CONTROL_MODE == "Software":
                shutter_mode = ShutterControlMode.Software
            else:
                raise ValueError(
                    f"VORTRAN_SHUTTER_CONTROL_MODE must be 'TTL' or 'Software', got {control._def.VORTRAN_SHUTTER_CONTROL_MODE!r}"
                )
            versalase = control.illumination_versalase.VersaLase(
                shutter_mode=shutter_mode,
                ttl_input=control.illumination_versalase.TtlInput(control._def.VORTRAN_TTL_INPUT),
            )
            illumination_controller = IlluminationController(
                low_level_devices.microcontroller,
                IntensityControlMode.Software,
                shutter_mode,
                LightSourceType.VersaLase,
                versalase,
            )
        elif light_source == LightSourceType.CephlaLaserEngineV2 and addons.squid_laser_engine is not None:
            illumination_controller = IlluminationController(
                low_level_devices.microcontroller,
                IntensityControlMode.Software,
                ShutterControlMode.TTL,
                LightSourceType.CephlaLaserEngineV2,
                addons.squid_laser_engine.light_source,
            )
            # the engine line for a wavelength is the port its TTL uses, so intensity and exposure reach the same line,
            # and its intensity goes through the calibration the controller resolves; both read live
            laser_engine_v2.wire_illumination(addons.squid_laser_engine, illumination_controller)
        else:
            illumination_controller = IlluminationController(low_level_devices.microcontroller)

        return Microscope(
            stage=stage,
            camera=camera,
            illumination_controller=illumination_controller,
            addons=addons,
            low_level_drivers=low_level_devices,
            simulated=simulated,
            skip_init=skip_init,
            confirm_objective_lowered=confirm_objective_lowered,
        )

    def __init__(
        self,
        stage: AbstractStage,
        camera: AbstractCamera,
        illumination_controller: IlluminationController,
        addons: MicroscopeAddons,
        low_level_drivers: LowLevelDrivers,
        stream_handler_callbacks: Optional[StreamHandlerFunctions] = NoOpStreamHandlerFunctions,
        simulated: bool = False,
        skip_prepare_for_use: bool = False,
        skip_init: bool = False,
        confirm_objective_lowered: Optional[Callable[[bool], bool]] = None,
    ):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        # Asked once at startup on a piezo-only system (no Qt here: the caller supplies the prompt), with whether the
        # stage homes (else only an objective changer moves).
        self._confirm_objective_lowered = confirm_objective_lowered
        self.startup_homing: StartupHoming = StartupHoming.NOT_RUN
        self._closed = False
        self._closed_event = threading.Event()  # set by close(): ends a homing claim's wait for the stage to stop

        # Who drives the stage: an acquisition, the loading-position move and the stay there, a control-server move,
        # a home. Each takes it before moving anything, from whichever thread it starts on (squid.stage.reservation).
        self.stage_motion = StageMotionReservation()
        # The homing claim (claim_stage_homing): at most one at a time; other motion is refused while it is held.
        self._stage_homing_lock = threading.Lock()
        self._stage_homing_claim: Optional[StageHomingClaim] = None
        self._stage_homing_listeners: List[Callable[[bool], None]] = []
        self._stage_homing_blocker: Optional[Callable[[], Optional[str]]] = None

        self.stage: AbstractStage = stage
        self.camera: AbstractCamera = camera
        self.illumination_controller: IlluminationController = illumination_controller

        self.addons = addons
        self.low_level_drivers = low_level_drivers

        self._simulated = simulated

        self.objective_store: ObjectiveStore = ObjectiveStore()
        self._laser_af_controller = None

        # Z lift (USE_Z_LIFT_STAGE): the Cephla Z stepper under the XY stage, with the V-308 as the focus Z.
        self.z_lift: Optional[squid.stage.lift.LiftStage] = getattr(stage, "lift", None)
        self.focus_wheel_router: Optional[squid.stage.lift.FocusWheelRouter] = None
        if self.z_lift is not None:
            self.z_lift.heights = squid.stage.lift.LiftHeights(control._def.Z_LIFT_HEIGHTS_PATH)
            # The format the software starts with; the GUI repoints this at its sample format selector.
            self.z_lift.current_format_fn = lambda: control._def.WELLPLATE_FORMAT

        # Centralized config management (assigning through the property below also
        # hands the same repository to the illumination controller).
        self._config_repo: Optional[ConfigRepository] = None
        self.config_repo = ConfigRepository()
        if isinstance(self.addons.camera_focus, SimulatedFocusCamera):
            self._connect_simulated_focus_camera(self.addons.camera_focus)

        # Note: Migration from acquisition_configurations to user_profiles is handled
        # by run_auto_migration() in main_hcs.py before Microscope is created

        # Load default profile (ensures configs exist)
        profiles = self.config_repo.get_available_profiles()
        if profiles:
            self.config_repo.load_profile(profiles[0])
        else:
            # Create a default profile if none exist - load_profile() will call
            # ensure_default_configs() to generate configs from illumination_channel_config.yaml
            self._log.info("No profiles found, creating 'default' profile")
            self.config_repo.create_profile("default")
            self.config_repo.load_profile("default")

        self.contrast_manager: ContrastManager = ContrastManager()
        self.stream_handler: StreamHandler = StreamHandler(handler_functions=stream_handler_callbacks)

        self.stream_handler_focus: Optional[StreamHandler] = None
        self.live_controller_focus: Optional[LiveController] = None
        if self.addons.camera_focus:
            self.stream_handler_focus = StreamHandler(handler_functions=NoOpStreamHandlerFunctions)
            self.live_controller_focus = LiveController(
                microscope=self,
                camera=self.addons.camera_focus,
                control_illumination=False,
                for_displacement_measurement=True,
            )

        self.live_controller: LiveController = LiveController(microscope=self, camera=self.camera)

        # Sync confocal mode from hardware (must be after LiveController creation)
        if control._def.ENABLE_SPINNING_DISK_CONFOCAL:
            self._sync_confocal_mode_from_hardware()

        if not skip_prepare_for_use:
            self._prepare_for_use(skip_init=skip_init)

    @property
    def config_repo(self) -> ConfigRepository:
        """Centralized config repository, shared by every consumer in this microscope."""
        return self._config_repo

    @config_repo.setter
    def config_repo(self, repo: ConfigRepository) -> None:
        # One shared cache: keep the illumination controller reading the same
        # repository so GUI-saved config edits take effect without a restart.
        if self._config_repo is not None:
            # A simulation keeps its laser AF settings apart from the real ones, also in another repository
            repo.laser_af_folder = self._config_repo.laser_af_folder
        self._config_repo = repo
        self.illumination_controller.config_repo = repo

    def _confirm_startup_homing(self, skip_init: bool, warm: bool) -> bool:
        """Piezo-only: the stop sign before startup moves what can hit the sample with the nosepiece up - the stage to
        its X and Y limit switches (not on a restart, skip_init, nor on a warm start), or an objective changer, which
        every startup turns to the default objective (a Xeryon re-homes first, even on a restart) with no Z motor to
        clear the objective. True when the nosepiece was confirmed lowered, False when startup needs no confirmation.
        Declined, or no one to ask: closes the hardware (construction fails, so no caller can) and raises, before
        anything of startup runs."""
        stage_homes = not skip_init and not warm and startup_needs_objective_prompt()
        changer_moves = control._def.IS_PIEZO_ONLY and self.addons.objective_changer is not None
        if not (stage_homes or changer_moves):
            return False
        if self._confirm_objective_lowered is None:
            self._log.error("Piezo-only: no one to confirm the nosepiece is lowered; closing the hardware")
            self.close()
            raise ObjectiveNotLoweredError(
                "Startup homing refused: piezo-only system and no one to confirm the objective is lowered; pass "
                "confirm_objective_lowered"
            )
        if not self._confirm_objective_lowered(stage_homes):
            self._log.info("Piezo-only: startup homing declined at the stop sign; closing the hardware")
            self.close()
            raise StartupHomingDeclined("Startup homing declined: the nosepiece was not lowered")
        return True

    def _prepare_for_use(self, skip_init: bool = False):
        mcu = self.low_level_drivers.microcontroller
        warm = mcu is not None and mcu.startup_was_warm  # a warm start homes no stage axis
        # Before anything moves: the piezo homes next (toward the sample), then X and Y go to their limit switches, then
        # an objective changer homes and turns.
        objective_lowered = self._confirm_startup_homing(skip_init, warm)
        self.low_level_drivers.prepare_for_use(skip_init=skip_init)
        # A warm start leaves the piezo where the controller says it is (and homes it when the controller has no code)
        self.addons.prepare_for_use(skip_init=skip_init, piezo_um=mcu.startup_piezo_um() if warm else None)

        # Configure serial watchdog for illumination safety (requires firmware v1.1+)
        if self.low_level_drivers.microcontroller:
            mcu = self.low_level_drivers.microcontroller
            if mcu.firmware_version >= (1, 1):
                timeout_s = control._def.WATCHDOG_TIMEOUT_S
                mcu.set_watchdog_timeout(timeout_s)
                mcu.wait_till_operation_is_completed()
                mcu.start_heartbeat(interval_s=timeout_s / 2)
                self._log.info(f"Illumination watchdog enabled: timeout={timeout_s}s, heartbeat={timeout_s / 2}s")
            else:
                self._log.warning(
                    f"Illumination watchdog not available: firmware v{mcu.firmware_version[0]}.{mcu.firmware_version[1]} "
                    "requires v1.1+"
                )

        self.camera.set_pixel_format(
            squid.config.CameraPixelFormat.from_string(control._def.CAMERA_CONFIG.PIXEL_FORMAT_DEFAULT)
        )
        if control._def.DEFAULT_TRIGGER_MODE == control._def.TriggerMode.HARDWARE:
            if not self.low_level_drivers.microcontroller:
                raise RuntimeError("Hardware trigger mode requires a microcontroller, but none is configured.")
            self._log.info("Setting acquisition mode to HARDWARE_TRIGGER")
            self.camera.set_acquisition_mode(CameraAcquisitionMode.HARDWARE_TRIGGER)
            self.low_level_drivers.microcontroller.set_trigger_mode(control._def.HARDWARE_TRIGGER_MODE)
            self.live_controller.trigger_mode = control._def.TriggerMode.HARDWARE
        else:
            self.camera.set_acquisition_mode(CameraAcquisitionMode.SOFTWARE_TRIGGER)
            self.live_controller.trigger_mode = control._def.TriggerMode.SOFTWARE

        if self.addons.camera_focus:
            self.addons.camera_focus.set_pixel_format(squid.config.CameraPixelFormat.from_string("MONO8"))
            self.addons.camera_focus.set_acquisition_mode(CameraAcquisitionMode.SOFTWARE_TRIGGER)

        if not skip_init:
            try:
                stage_config = self.stage.get_config()
                x_config = stage_config.X_AXIS
                y_config = stage_config.Y_AXIS
                z_config = stage_config.Z_AXIS
                self._log.info(
                    f"Setting stage limits: x=[{x_config.MIN_POSITION},{x_config.MAX_POSITION}], "
                    f"y=[{y_config.MIN_POSITION},{y_config.MAX_POSITION}], "
                    f"z=[{z_config.MIN_POSITION},{z_config.MAX_POSITION}]"
                )
                self.stage.set_limits(
                    x_pos_mm=x_config.MAX_POSITION,
                    x_neg_mm=x_config.MIN_POSITION,
                    y_pos_mm=y_config.MAX_POSITION,
                    y_neg_mm=y_config.MIN_POSITION,
                    z_pos_mm=z_config.MAX_POSITION,
                    z_neg_mm=z_config.MIN_POSITION,
                )
                if self.z_lift is not None:
                    self._log.info(f"Setting Z lift limits: [{self.z_lift.min_mm},{self.z_lift.max_mm}]")
                    self.z_lift.apply_limits()
                if warm:
                    # The controller vouched that the stage is still homed under this configuration (the
                    # Microcontroller's startup query): no home_xyz and no lift raise. The stage stays where the last
                    # session left it.
                    self.startup_homing = StartupHoming.ALREADY_HOMED
                else:
                    self.home_xyz(objective_lowered=objective_lowered)
                    self._raise_z_lift_to_sample_height()
                    self.startup_homing = StartupHoming.HOMED
            except TimeoutError:
                self._log.error("Hardware setup timed out, resetting microcontroller")
                if self.low_level_drivers.microcontroller:
                    self.low_level_drivers.microcontroller.reset()
                raise

        if self.z_lift is not None and control._def.Z_LIFT_FOCUS_WHEEL_DRIVES_PI:
            self._start_focus_wheel_router()

        if self.addons.objective_changer:
            if (
                control._def.USE_XERYON
                and self.startup_homing is StartupHoming.ALREADY_HOMED
                and squid.stage.utils.z_is_referenced()
            ):
                # A normal startup has homed (a V-308: retracted) Z by now; a warm one homed nothing, so Z is where
                # the last session left it (after a crash, possibly at focus height). It retracts before the Xeryon
                # moves. (A turret's home() retracts Z itself.)
                squid.stage.utils.retract_objective(self.stage)
            # Xeryon always re-homes (findIndex is fast and required). The turret skips
            # homing on a software restart: the controller retains its position counter
            # across close()/re-init (the motor is de-energized but the drive stays
            # powered), so a re-home would just be wasted motion - unless the drive is
            # still in homing mode, which says the last homing was cut off and its counter
            # is the drive's own, not the host's.
            if control._def.USE_XERYON or not skip_init:
                self.addons.objective_changer.home()  # a turret homes with Z retracted and leaves it there
            elif self.addons.objective_changer.homing_unfinished:
                self._log.warning("The turret's last homing never finished: homing before trusting its counter")
                self.addons.objective_changer.home()
            if control._def.USE_XERYON:
                self.addons.objective_changer.setSpeed(control._def.XERYON_SPEED)
            try:
                if control._def.USE_XERYON:
                    self.addons.objective_changer.move_to_objective(control._def.DEFAULT_OBJECTIVE)
                else:
                    # Turret: when Z was just homed it sits at the home reference (0.0, below the
                    # working soft floor), so don't restore Z to it after rotating — the cached-Z
                    # restore at GUI startup positions Z. Later objective changes (Z not freshly
                    # homed) restore the live focus position as before.
                    restore_z = skip_init or not control._def.HOMING_ENABLED_Z
                    self.addons.objective_changer.move_to_objective(control._def.DEFAULT_OBJECTIVE, restore_z=restore_z)
            except KeyError as e:
                raise RuntimeError(
                    f"DEFAULT_OBJECTIVE={control._def.DEFAULT_OBJECTIVE!r} "
                    f"is not configured for the active objective changer"
                ) from e

    def _sync_confocal_mode_from_hardware(self) -> bool:
        """Sync confocal mode state from spinning disk hardware.

        Queries the actual hardware state (XLight disk position or Dragonfly modality)
        and updates the live controller accordingly.
        This ensures correct channel settings are used in both GUI and headless modes.

        Returns:
            True if sync was successful, False if hardware query failed.
        """
        confocal_mode = False
        sync_successful = True

        if self.addons.dragonfly is not None:
            try:
                modality = self.addons.dragonfly.get_modality()
                confocal_mode = modality == "CONFOCAL" if modality else False
            except Exception as e:
                self._log.warning(f"Could not query Dragonfly modality: {e}")
                sync_successful = False
        elif self.addons.xlight is not None:
            try:
                # XLight returns 0 for widefield, 1 for confocal
                disk_position = self.addons.xlight.get_disk_position()
                confocal_mode = bool(disk_position)
            except Exception as e:
                self._log.warning(f"Could not query XLight disk position: {e}")
                sync_successful = False

        if sync_successful:
            self.live_controller.sync_confocal_mode_from_hardware(confocal_mode)
        else:
            self._log.warning(
                "Confocal mode could not be synchronized from hardware; " "keeping existing live controller state."
            )
        return sync_successful

    def set_confocal_mode(self, confocal: bool) -> None:
        """Set confocal/widefield mode and move the spinning disk.

        This is the preferred method for headless scripts to switch imaging modes.
        It updates both the hardware and the live controller.

        Args:
            confocal: True for confocal mode, False for widefield mode.

        Raises:
            RuntimeError: If spinning disk confocal is not enabled or hardware unavailable, or the laser could not be
                lowered to the widefield limit.
        """
        if not control._def.ENABLE_SPINNING_DISK_CONFOCAL:
            raise RuntimeError("Spinning disk confocal is not enabled in configuration")

        if not confocal and not self.live_controller.prepare_for_widefield():
            raise RuntimeError("Could not lower the laser to the widefield limit: the disk was not moved")

        if self.addons.dragonfly is not None:
            modality = "CONFOCAL" if confocal else "BF"
            self.addons.dragonfly.set_modality(modality)
        elif self.addons.xlight is not None:
            # XLight: 1 for confocal, 0 for widefield
            self.addons.xlight.set_disk_position(1 if confocal else 0)
        else:
            raise RuntimeError("No spinning disk hardware available")

        self.live_controller.toggle_confocal_widefield(confocal)
        if confocal:
            self.live_controller.reapply_laser_intensity()

    def is_confocal_mode(self) -> bool:
        """Check if currently in confocal mode.

        Returns:
            True if in confocal mode, False if in widefield mode.
        """
        return self.live_controller.is_confocal_mode()

    def update_camera_functions(self, functions: StreamHandlerFunctions) -> None:
        """Update the stream handler callback functions for the main camera.

        Args:
            functions: New callback functions for frame handling.
        """
        self.stream_handler.set_functions(functions)

    def update_camera_focus_functions(self, functions: StreamHandlerFunctions) -> None:
        """Update the stream handler callback functions for the focus camera.

        Args:
            functions: New callback functions for frame handling.

        Raises:
            ValueError: If no focus camera is configured.
        """
        if not self.addons.camera_focus:
            raise ValueError("No focus camera, cannot change its stream handler functions.")

        self.stream_handler_focus.set_functions(functions)

    def initialize_core_components(self) -> None:
        """Initialize and home core hardware components like piezo stage."""
        if self.addons.piezo_stage:
            self.addons.piezo_stage.home()

    def setup_hardware(self) -> None:
        """Set up camera frame callbacks and start streaming for focus camera if present."""
        self.camera.add_frame_callback(self.stream_handler.on_new_frame)
        self.camera.enable_callbacks(True)

        if self.addons.camera_focus:
            self.addons.camera_focus.add_frame_callback(self.stream_handler_focus.on_new_frame)
            self.addons.camera_focus.enable_callbacks(True)
            self.addons.camera_focus.start_streaming()

    def acquire_image(self) -> np.ndarray:
        """Acquire a single image from the camera.

        Turns on illumination, triggers the camera, reads the frame, and turns off
        illumination. The trigger mode (software vs hardware) is determined by the
        live controller configuration.

        Returns:
            The acquired image as a numpy array.

        Raises:
            RuntimeError: If the camera fails to return a frame.
        """
        using_software_trigger = self.live_controller.trigger_mode == control._def.TriggerMode.SOFTWARE

        with self.live_controller.use_current_channel("acquire_image") as light:  # wakes the line, opens its shutter
            if not light.wait_until_ready():  # e.g. the 560 restarting after its idle-off: no dark image
                raise RuntimeError("Failed to acquire image: the illumination did not become ready")
            # turn on illumination and send trigger
            if using_software_trigger:
                self.live_controller.turn_on_illumination()
                self._wait_for_microcontroller()
                self.camera.send_trigger()
            elif self.live_controller.trigger_mode == control._def.TriggerMode.HARDWARE:
                self.low_level_drivers.microcontroller.send_hardware_trigger(
                    control_illumination=True, illumination_on_time_us=self.camera.get_exposure_time() * 1000
                )

            try:
                # read a frame from camera
                image = self.camera.read_frame()
                if image is None:
                    self._log.error("camera.read_frame() returned None")
                    raise RuntimeError("Failed to acquire image: camera.read_frame() returned None")
                return image
            finally:
                # always turn off illumination when using software trigger
                if using_software_trigger:
                    self.live_controller.turn_off_illumination()

    def _get_channel_or_raise(self, objective: str, channel_name: str):
        config = self.live_controller.get_channel_by_name(objective, channel_name)
        if config is None:
            available = [ch.name for ch in self.live_controller.get_channels(objective)]
            raise ValueError(f"Channel '{channel_name}' not found for objective '{objective}'. Available: {available}")
        return config

    def save_image(self, image: np.ndarray, path: str) -> str:
        """Save an image to the given path.

        Extension is determined by dtype: tiff for uint16, otherwise
        Acquisition.IMAGE_FORMAT. Any existing extension in path is replaced.

        Args:
            image: Image array to save.
            path: Output file path (extension is overridden).

        Returns:
            The actual path the image was saved to.
        """
        extension = "tiff" if image.dtype == np.uint16 else control._def.Acquisition.IMAGE_FORMAT
        p = Path(path).with_suffix(f".{extension}")
        p.parent.mkdir(parents=True, exist_ok=True)
        imageio.imwrite(str(p), image)
        self._log.info(f"Image saved to {p}")
        return str(p)

    # TODO: LaserAutofocusController is a higher-level controller that orchestrates
    # hardware primitives. It should not live on Microscope long-term. It's here
    # temporarily so headless scripts get laser AF without manually wiring up the
    # controller and handling objective-change reloads. Once we have a proper
    # acquisition API layer, move this there.

    @property
    def laser_autofocus_controller(self):
        """Public accessor for the (possibly lazily-initialized) laser AF controller.

        Returns None when the controller has not been constructed yet. Use
        perform_laser_af() to trigger lazy init, or have an external owner (e.g. the
        HCS GUI) pre-populate _laser_af_controller during setup so both call paths
        share the same instance.
        """
        return self._laser_af_controller

    def _connect_simulated_focus_camera(self, camera: SimulatedFocusCamera) -> None:
        """Let the simulated focus camera show what laser autofocus would see, from where z is, the objective in use
        and the AF laser.

        The laser AF settings of a simulation are kept apart from the real ones of the profile. When z is real the
        camera stays dark and has a third place for them, where there is never a reference: a made-up spot, or a
        reference made on one, must not move a real stage.
        """
        if not _z_is_simulated(self._simulated):
            self._log.warning("The laser AF camera is simulated but z is not: its image stays dark")
            self.config_repo.laser_af_folder = "laser_af_configs_simulated_dark"
            return
        self.config_repo.laser_af_folder = "laser_af_configs_simulated"

        def z_um() -> float:
            z_um = self.stage.get_pos().z_mm * 1000
            if self.addons.piezo_stage is not None:
                z_um += self.addons.piezo_stage.position
            if control._def.USE_XERYON and self.addons.objective_changer.retracted:
                # It moved the stage down for a longer objective, which is in focus there
                z_um += self.addons.objective_changer.position2_offset * 1000
            return z_um

        def objective() -> laser_af_optics.Objective:
            name = self.objective_store.current_objective
            info = self.objective_store.objectives_dict[name]
            return laser_af_optics.Objective(
                magnification=info["magnification"],
                na=info["NA"],
                tube_lens_f_mm=info["tube_lens_f_mm"],
                immersion=control._def.get_immersion(name),
            )

        def optics() -> laser_af_optics.LaserAFOptics:
            return laser_af_optics.LaserAFOptics(
                beam_offset_mm=control._def.SIMULATED_LASER_AF_BEAM_OFFSET_MM,
                camera_lens_mm=control._def.SIMULATED_LASER_AF_CAMERA_LENS_MM,
                beam_diameter_mm=control._def.SIMULATED_LASER_AF_BEAM_DIAMETER_MM,
                wavelength_nm=control._def.SIMULATED_LASER_AF_WAVELENGTH_NM,
                coverslip_um=control._def.SIMULATED_LASER_AF_COVERSLIP_UM,
            )

        scene = laser_af_optics.LaserAFScene(
            z_um=z_um,
            x_mm=lambda: self.stage.get_pos().x_mm,
            laser_is_on=lambda: bool(self.low_level_drivers.sim_serial.pin_level.get(MCU_PINS.AF_LASER)),
            objective=objective,
            optics=optics,
            tilt_um_per_mm=lambda: control._def.SIMULATED_LASER_AF_TILT_UM_PER_MM,
        )
        camera.connect(scene.reflections)

    def _ensure_laser_af_controller(self):
        if self._laser_af_controller is None:
            if not control._def.SUPPORT_LASER_AUTOFOCUS:
                raise RuntimeError("Laser autofocus is not enabled (SUPPORT_LASER_AUTOFOCUS=False)")
            if not self.addons.camera_focus:
                raise RuntimeError("No focus camera available for laser autofocus")
            from control.core.laser_auto_focus_controller import LaserAutofocusController

            self._laser_af_controller = LaserAutofocusController(
                microcontroller=self.low_level_drivers.microcontroller,
                camera=self.addons.camera_focus,
                liveController=self.live_controller_focus,
                stage=self.stage,
                piezo=self.addons.piezo_stage,
                objectiveStore=self.objective_store,
            )

    def perform_laser_af(self, target_um: float = 0.0) -> bool:
        """Perform laser autofocus at the current position.

        Args:
            target_um: Target displacement from reference in micrometers.
                0.0 means move to the reference focal plane.

        Returns:
            True if autofocus succeeded, False otherwise.

        Raises:
            RuntimeError: If laser autofocus is not configured or not initialized.
        """
        self._ensure_laser_af_controller()
        if not self._laser_af_controller.is_initialized:
            raise RuntimeError(
                "Laser autofocus is not initialized. "
                "Call initialize_auto() and set_reference() first, or ensure a cached configuration exists."
            )
        success = self._laser_af_controller.move_to_target(target_um)
        if success:
            self._log.info(f"Laser AF succeeded (target={target_um} µm)")
        else:
            self._log.warning(f"Laser AF failed (target={target_um} µm)")
        return success

    # TODO: Move to MultiPointController in the future.

    def acquire_single_fov(
        self,
        channel_names: List[str],
        save_path: str,
        NZ: int = 1,
        deltaZ_mm: float = 0.0,
        z_stacking_config: str = "FROM BOTTOM",
        z_stack_order: str = "CHANNEL FIRST",
    ) -> List[str]:
        """Acquire a C+Z stack at the current position.

        Iterates over z-planes and channels, saving each image to save_path.
        File naming follows the acquisition pipeline convention:
        ``0_0_{z}_{channel_name}.{ext}``

        Args:
            channel_names: List of illumination channel names to acquire.
            save_path: Directory to save images into (created if needed).
            NZ: Number of z-planes.
            deltaZ_mm: Z step size in mm (positive = upward).
            z_stacking_config: "FROM BOTTOM", "FROM CENTER", or "FROM TOP".
            z_stack_order: "CHANNEL FIRST" (every channel at each z-plane) or
                "Z FIRST" (the full z-stack in one channel before the next).

        Returns:
            List of saved file paths.
        """
        objective = self.objective_store.current_objective
        configs = [self._get_channel_or_raise(objective, name) for name in channel_names]

        VALID_Z_STACKING_CONFIGS = {"FROM BOTTOM", "FROM CENTER", "FROM TOP"}
        if z_stacking_config not in VALID_Z_STACKING_CONFIGS:
            raise ValueError(
                f"Invalid z_stacking_config '{z_stacking_config}'. Must be one of: {VALID_Z_STACKING_CONFIGS}"
            )
        if z_stack_order not in control._def.Z_STACK_ORDERS:
            raise ValueError(f"Invalid z_stack_order '{z_stack_order}'. Must be one of: {control._def.Z_STACK_ORDERS}")

        Path(save_path).mkdir(parents=True, exist_ok=True)

        deltaZ = deltaZ_mm
        if z_stacking_config == "FROM TOP":
            deltaZ = -abs(deltaZ_mm)

        z_start = self.stage.get_pos().z_mm

        # Move to start of z-stack
        if NZ > 1 and z_stacking_config == "FROM CENTER":
            self.stage.move_z(-deltaZ * round((NZ - 1) / 2.0))
            time.sleep(squid.stage.utils.z_stabilization_time_s())

        def snap(config, z_level):
            self.live_controller.set_microscope_mode(config)
            self._wait_for_microcontroller()

            image = self.acquire_image()

            channel_name_safe = config.name.replace(" ", "_")
            file_id = f"0_0_{z_level}_{channel_name_safe}"
            saved_paths.append(self.save_image(image, str(Path(save_path) / file_id)))

        def step_z(dz):
            self.stage.move_z(dz)
            time.sleep(squid.stage.utils.z_stabilization_time_s())

        saved_paths = []
        try:
            if z_stack_order == "Z FIRST":
                # Return to the stack start with an absolute move: a relative move back would not exactly
                # undo the stack's steps (each move is rounded to microsteps), drifting channel by channel.
                stack_start_mm = self.stage.get_pos().z_mm
                for config_idx, config in enumerate(configs):
                    if config_idx > 0 and NZ > 1:
                        self.stage.move_z_to(stack_start_mm)
                        time.sleep(squid.stage.utils.z_stabilization_time_s())
                    for z_level in range(NZ):
                        snap(config, z_level)
                        if z_level < NZ - 1:
                            step_z(deltaZ)
            else:
                for z_level in range(NZ):
                    for config in configs:
                        snap(config, z_level)
                    if z_level < NZ - 1:
                        step_z(deltaZ)
        finally:
            # Always return Z to starting position
            try:
                self.stage.move_z_to(z_start)
            except Exception as e:
                self._log.error(f"Failed to return Z to start position {z_start} mm: {e}")

        self._log.info(f"Acquired {len(saved_paths)} images ({len(configs)} channels x {NZ} z-planes)")
        return saved_paths

    @property
    def stage_homing_in_progress(self) -> bool:
        """True while a homing claim is held: other motion is refused and live stays paused."""
        return self._stage_homing_claim is not None

    def add_stage_homing_listener(self, listener: Callable[[bool], None]) -> None:
        """Call listener(True) when a homing claim is taken and listener(False) when it is released, from whichever
        thread takes or releases it. A claim's False always comes before the next claim's True. listener(False) runs
        just before the claim clears: stage_homing_in_progress is still True then, and a claim taken from the
        listener is refused."""
        self._stage_homing_listeners.append(listener)

    def set_stage_homing_blocker(self, blocker: Optional[Callable[[], Optional[str]]]) -> None:
        """blocker() says why the stage must not home now (e.g. "an acquisition is running"), or returns None.
        Every claim_stage_homing consults it first, whoever claims (the GUI, the control server, a script): one
        exclusion for every home. No Qt here: the caller supplies it. It runs on whichever thread claims, with no
        lock held, so it must only read plain state (flags, thread liveness), never touch a widget or send a
        command. None removes it."""
        self._stage_homing_blocker = blocker

    def claim_stage_homing(self, operation: str) -> StageHomingClaim:
        """Take the stage for one homing operation: pause live and refuse other motion until the claim is released
        (StageHomingClaim.release_when_stopped). Raises StageHomingRefused, with nothing claimed, while the blocker
        (set_stage_homing_blocker) gives a reason, and StageHomingInProgressError if a claim is already held."""
        blocker = self._stage_homing_blocker
        reason = blocker() if blocker is not None else None
        if reason:
            self._log.info(f"{operation} refused: {reason}")
            raise StageHomingRefused(operation, reason)
        with self._stage_homing_lock:
            if self._stage_homing_claim is not None:
                raise StageHomingInProgressError("stage homing in progress")
            try:
                # The claim holds the stage-motion reservation: refused while anything else drives the stage (an
                # acquisition, the loading position, a control-server move), and refusing them while it homes.
                hold = self.stage_motion.take(STAGE_HOMING)
            except StageMotionRefused as e:
                self._log.info(f"{operation} refused: {e.reason}")
                raise StageHomingRefused(operation, e.reason) from None
            claim = StageHomingClaim(self, operation, hold)
            self._stage_homing_claim = claim
        try:
            claim.was_live = self.live_controller.is_live
            if claim.was_live:
                self.stop_live()
        except BaseException:
            # Nothing has moved under this claim, and the caller never gets it to release: give it back now.
            self._clear_stage_homing_claim(claim)
            raise
        self._log.info(f"{operation}: stage homing claimed (live was {'on' if claim.was_live else 'off'})")
        self._notify_stage_homing_listeners(True)
        return claim

    def _clear_stage_homing_claim(self, claim: StageHomingClaim) -> None:
        with self._stage_homing_lock:
            if self._stage_homing_claim is claim:
                self._stage_homing_claim = None
            claim.hold.release()

    def release_stage_motion_when_stopped(self, hold: StageMotionHold, after_failed_move: bool = False) -> None:
        """Give hold back once the stage reports it stopped (AbstractStage.reports_stopped), from a watcher thread: the
        hold of a move started without waiting for it, or of a move that raised with its command sent
        (after_failed_move: a timeout leaves the controller moving), covers the motion, not just the call. A stage that
        never reports stopped keeps it held (a homing claim does the same); the watcher ends if the microscope
        closes."""
        if after_failed_move:
            hold.reason = STAGE_UNSETTLED
            self._log.error(f"{STAGE_UNSETTLED}: stage moves stay refused until it does")

        def release_once_stopped():
            while not self._stage_reports_stopped():
                if self._closed_event.wait(STAGE_STOP_POLL_S):
                    return
            hold.release()

        threading.Thread(target=release_once_stopped, daemon=True, name="stage-motion-release").start()

    def _end_stage_homing(self, claim: StageHomingClaim) -> None:
        """StageHomingClaim's release, once the stage reported it stopped: resume live if it was running before, tell
        the listeners, and only then clear the claim.

        The claim stays held until the end, so a new claim (which is refused until the clear) always finds live as
        this one left it and is announced after this one's False. No lock is held while start_live() or the listeners
        run: a claim attempted from them is refused, it cannot deadlock.
        """
        try:
            if claim.was_live and not self._closed:
                try:
                    self.start_live()
                except Exception as e:
                    self._log.error(f"Could not resume live after {claim.operation}: {e}")
            self._log.info(f"{claim.operation}: the stage reports stopped; stage homing released")
            self._notify_stage_homing_listeners(False)
        finally:
            self._clear_stage_homing_claim(claim)

    def _notify_stage_homing_listeners(self, active: bool) -> None:
        for listener in list(self._stage_homing_listeners):
            try:
                listener(active)
            except Exception as e:
                self._log.error(f"Stage homing listener failed: {e}")

    def _stage_reports_stopped(self) -> bool:
        try:
            return self.stage.reports_stopped() is True
        except Exception as e:
            self._log.debug(f"Asking the stage whether it stopped failed: {e}")
            return False

    def _refuse_motion_while_homing(self) -> None:
        if self.stage_homing_in_progress:
            raise StageHomingInProgressError("stage homing in progress")

    def home_xyz(self, objective_lowered: bool = False, claim: Optional[StageHomingClaim] = None) -> None:
        """Home the X, Y, and Z axes based on configuration settings, holding a homing claim (taken here unless one
        is passed in) while it runs.

        On a piezo-only system an XY home needs objective_lowered=True, checked before anything moves. Taking the
        claim raises StageHomingRefused, with nothing moved, while the homing blocker gives a reason
        (set_stage_homing_blocker). A claim passed in belongs to this call: it is released (once the stage reports
        stopped) on every exit, a refused confirmation included.
        """
        try:
            self._require_home_confirmation(objective_lowered, "Home XYZ")
            if claim is None:
                claim = self.claim_stage_homing("Home XYZ")
            self._home_xyz(objective_lowered)
        finally:
            if claim is not None:
                claim.release_when_stopped()

    def home_stage(self, objective_lowered: bool = False, claim: Optional[StageHomingClaim] = None) -> None:
        """Home stage: home_xyz, then finish as startup does with no cached position - the Z lift to the sample
        format's working height and, when Z is referenced, Z to its safety position. Claim and confirmation as
        home_xyz."""
        try:
            self._require_home_confirmation(objective_lowered, "Home stage")
            if claim is None:
                claim = self.claim_stage_homing("Home stage")
            self._home_xyz(objective_lowered)
            self._raise_z_lift_to_sample_height()
            if squid.stage.utils.z_is_referenced():
                squid.stage.utils.move_z_axis_to_safety_position(self.stage)
        finally:
            if claim is not None:
                claim.release_when_stopped()

    @staticmethod
    def _require_home_confirmation(objective_lowered: bool, operation: str) -> None:
        # First, before the Z home, the lift, the V-308 retract and the Y +20 mm move.
        if control._def.HOMING_ENABLED_X and control._def.HOMING_ENABLED_Y:
            require_objective_lowered(objective_lowered, operation)

    def _home_xyz(self, objective_lowered: bool) -> None:
        """The homing sequence. Homes Z first if enabled, then (for a V-308 focus stage) ensures Z is referenced and
        retracts it to the objective-clear end before moving XY, then performs a coordinated
        X/Y homing sequence that avoids the plate clamp actuation post by moving Y first,
        homing X, moving X clear, then homing Y. Moves through self.stage, never the refusing Microscope methods.
        """
        if control._def.HOMING_ENABLED_Z and not control._def.USE_PI_FOCUS_STAGE:
            self.stage.home(x=False, y=False, z=True, theta=False, objective_lowered=objective_lowered)

        # Z lift: down to its bottom sensor first, taking the sample away from the objective before anything moves.
        if self.z_lift is not None:
            self.z_lift.home()

        # The V-308 voice coil has no self-locking, so before sweeping XY make sure the objective
        # is clear: home(z) references-if-needed and drives Z to the retracted position
        # (the positive travel limit when PI_FOCUS_HOME_TO_POSITIVE_LIMIT is set, e.g. an upright
        # system; otherwise OBJECTIVE_RETRACTED_POS_MM). Gated on the PI stage so Cephla/Prior
        # behaviour is unchanged.
        if control._def.USE_PI_FOCUS_STAGE:
            self._log.info("Homing Z (V-308) to the retracted position before XY homing.")
            self.stage.home(x=False, y=False, z=True, theta=False, objective_lowered=objective_lowered)

        if control._def.HOMING_ENABLED_X and control._def.HOMING_ENABLED_Y:
            # The plate clamp actuation post can get in the way of homing if we start with
            # the stage in "just the wrong" position.  Blindly moving the Y out 20, then home x
            # and move x over 20 , guarantees we'll clear the post for homing.  If we are <20mm
            # from the end travel of either axis, we'll just stop at the extent without consequence.
            #
            # The one odd corner case is if the system gets shut down in the loading position.
            # in that case, we drive off of the loading position and the clamp closes quickly.
            # This doesn't seem to cause problems, and there isn't a clean way to avoid the corner
            # case.
            self._log.info("Moving y+20, then x->home->+50 to make sure system is clear for homing.")
            self.stage.move_y(20)
            self.stage.home(x=True, y=False, z=False, theta=False, objective_lowered=objective_lowered)
            self.stage.move_x(50)

            self._log.info("Homing the Y axis...")
            self.stage.home(x=False, y=True, z=False, theta=False, objective_lowered=objective_lowered)

    def _raise_z_lift_to_sample_height(self) -> None:
        """After homing, raise the Z lift to the working height saved for the sample format; with none it stays
        lowered. Not when Squid was closed at the loading position: the GUI starts there again, lift lowered."""
        if self.z_lift is None:
            return
        if squid.stage.utils.load_loading_state() is not None:
            self._log.info("Squid was closed at the loading position: the Z lift stays lowered.")
            return
        sample_format = self.z_lift.current_format()
        height = self.z_lift.sample_height_mm()
        if height is None:
            self._log.info(f"Z lift: no height saved for {sample_format}, leaving it lowered.")
            return
        self._log.info(f"Z lift: raising to the {sample_format} height, {height:.3f} mm.")
        self.z_lift.move_to(height)

    def _start_focus_wheel_router(self) -> None:
        """Hand the control panel's focus wheel to the V-308 (it would otherwise move the lift)."""
        mcu = self.low_level_drivers.microcontroller
        if not mcu.supports_focus_wheel_to_host():
            version = ".".join(str(v) for v in mcu.firmware_version)
            needed = ".".join(str(v) for v in control._def.FOCUS_WHEEL_TO_HOST_MIN_FIRMWARE)
            self._log.warning(
                f"Firmware {version} cannot route the focus wheel to the V-308 (needs {needed}); "
                "the focus wheel keeps moving the Z lift."
            )
            return
        mm_per_tick = squid.stage.lift.default_focus_wheel_mm_per_tick(squid.config.get_stage_config().Z_AXIS)
        self.focus_wheel_router = squid.stage.lift.FocusWheelRouter(
            mcu,
            self.stage.z_stage,
            mm_per_tick,
            max_speed_mm_s=control._def.PI_FOCUS_WHEEL_MAX_SPEED_UM_S / 1000.0,
        )
        self.focus_wheel_router.start()

    def move_x(self, distance: float, blocking: bool = True) -> None:
        """Move the stage by a relative distance along the X axis.

        Args:
            distance: Distance to move in mm (positive or negative).
            blocking: If True, wait for movement to complete before returning.

        Raises:
            StageHomingInProgressError: While the stage is homing.
        """
        self._refuse_motion_while_homing()
        self.stage.move_x(distance, blocking=blocking)

    def move_y(self, distance: float, blocking: bool = True) -> None:
        """Move the stage by a relative distance along the Y axis.

        Args:
            distance: Distance to move in mm (positive or negative).
            blocking: If True, wait for movement to complete before returning.

        Raises:
            StageHomingInProgressError: While the stage is homing.
        """
        self._refuse_motion_while_homing()
        self.stage.move_y(distance, blocking=blocking)

    def move_z(self, distance: float, blocking: bool = True) -> None:
        """Move the stage by a relative distance along the Z axis.

        Args:
            distance: Distance to move in mm (positive or negative).
            blocking: If True, wait for movement to complete before returning.

        Raises:
            StageHomingInProgressError: While the stage is homing.
        """
        self._refuse_motion_while_homing()
        self.stage.move_z(distance, blocking=blocking)

    def move_x_to(self, position: float, blocking: bool = True) -> None:
        """Move the stage to an absolute X position.

        Args:
            position: Target position in mm.
            blocking: If True, wait for movement to complete before returning.

        Raises:
            StageHomingInProgressError: While the stage is homing.
        """
        self._refuse_motion_while_homing()
        self.stage.move_x_to(position, blocking=blocking)

    def move_y_to(self, position: float, blocking: bool = True) -> None:
        """Move the stage to an absolute Y position.

        Args:
            position: Target position in mm.
            blocking: If True, wait for movement to complete before returning.

        Raises:
            StageHomingInProgressError: While the stage is homing.
        """
        self._refuse_motion_while_homing()
        self.stage.move_y_to(position, blocking=blocking)

    def get_x(self) -> float:
        """Get the current X position of the stage.

        Returns:
            Current X position in mm.
        """
        return self.stage.get_pos().x_mm

    def get_y(self) -> float:
        """Get the current Y position of the stage.

        Returns:
            Current Y position in mm.
        """
        return self.stage.get_pos().y_mm

    def get_z(self) -> float:
        """Get the current Z position of the stage.

        Returns:
            Current Z position in mm.
        """
        return self.stage.get_pos().z_mm

    def get_image_pixel_size_um(self) -> Optional[float]:
        """Return µm per displayed-image pixel for the current objective and camera binning.

        Returns None when either the objective lens factor or the binned camera pixel
        size is unavailable; callers should treat that as "navigation unavailable".
        Some camera drivers raise NotImplementedError for unknown sensor models — those
        are folded into the None case so callers don't need their own try/except.
        """
        try:
            factor = self.objective_store.get_pixel_size_factor()
            binned_um = self.camera.get_pixel_size_binned_um()
        except (NotImplementedError, AttributeError):
            return None
        if factor is None or binned_um is None:
            return None
        return factor * binned_um

    def move_z_to(self, z_mm: float, blocking: bool = True) -> None:
        """Move the stage to an absolute Z position.

        Args:
            z_mm: Target position in mm.
            blocking: If True, wait for movement to complete before returning.

        Raises:
            StageHomingInProgressError: While the stage is homing.
        """
        self._refuse_motion_while_homing()
        self.stage.move_z_to(z_mm, blocking=blocking)

    def start_live(self) -> None:
        """Start live view streaming from the camera."""
        self.camera.start_streaming()
        self.live_controller.start_live()

    def stop_live(self) -> None:
        """Stop live view streaming from the camera."""
        self.live_controller.stop_live()
        self.camera.stop_streaming()

    def _wait_for_microcontroller(self, timeout: float = 5.0, error_message: Optional[str] = None) -> None:
        """Wait for the microcontroller to complete the current operation.

        Args:
            timeout: Maximum time to wait in seconds.
            error_message: Custom error message for timeout errors.

        Raises:
            TimeoutError: If operation does not complete within timeout.
        """
        try:
            self.low_level_drivers.microcontroller.wait_till_operation_is_completed(timeout)
        except TimeoutError as e:
            self._log.error(error_message or "Microcontroller operation timed out!")
            raise e

    def close(self) -> None:
        """Close the microscope and release all hardware resources.

        Attempts to cleanly shut down all hardware components. Errors during
        shutdown are logged but do not prevent other components from being closed.
        Calling close() more than once is a no-op.
        """
        if self._closed:
            return
        self._closed = True
        self._closed_event.set()  # a homing claim waiting for the stage to stop gives up

        try:
            self.stop_live()
        except Exception as e:
            self._log.warning(f"Error stopping live view during close: {e}")

        # Turn an external light source's lines off first, while everything else is still connected.
        try:
            self.illumination_controller.close()
        except Exception as e:
            self._log.warning(f"Error closing illumination: {e}")

        if self.focus_wheel_router is not None:
            try:
                self.focus_wheel_router.stop()  # the wheel stays in TO_HOST: with no Squid it moves nothing
            except Exception as e:
                self._log.warning(f"Error stopping the focus wheel router: {e}")

        try:
            self.stage.close()  # stage-owned transports, e.g. the PI C-414 serial handle
        except Exception as e:
            self._log.warning(f"Error closing stage: {e}")

        if self.low_level_drivers.microcontroller:
            try:
                # A lock the GUI set (a Z lift system at the loading position) is not left behind: with Squid
                # closed the joystick works on its own again.
                self.low_level_drivers.microcontroller.unlock_panel()
            except Exception as e:
                self._log.warning(f"Error unlocking the control panel: {e}")
            try:
                self.low_level_drivers.microcontroller.close()
            except Exception as e:
                self._log.warning(f"Error closing microcontroller: {e}")

        if self.addons.emission_filter_wheel:
            try:
                self.addons.emission_filter_wheel.close()
            except Exception as e:
                self._log.warning(f"Error closing emission filter wheel: {e}")

        if self.addons.camera_focus:
            try:
                self.addons.camera_focus.close()
            except Exception as e:
                self._log.warning(f"Error closing focus camera: {e}")

        if self.addons.squid_laser_engine:
            try:
                self.addons.squid_laser_engine.close()
            except Exception as e:
                self._log.warning(f"Error closing squid laser engine: {e}")

        if self.addons.dragonfly is not None:
            try:
                self.addons.dragonfly.close()
            except Exception as e:
                self._log.warning(f"Error closing Dragonfly: {e}")

        if self.addons.fluidics is not None:
            try:
                self.addons.fluidics.close()
            except Exception as e:
                self._log.warning(f"Error closing fluidics: {e}")

        try:
            self.camera.close()
        except Exception as e:
            self._log.warning(f"Error closing camera: {e}")

    def move_to_position(self, x: float, y: float, z: float) -> None:
        """Move the stage to an absolute XYZ position.

        Args:
            x: Target X position in mm.
            y: Target Y position in mm.
            z: Target Z position in mm.

        Raises:
            StageHomingInProgressError: While the stage is homing.
        """
        self._refuse_motion_while_homing()
        self.move_x_to(x)
        self.move_y_to(y)
        self.move_z_to(z)

    # TODO: Profile management is application-level config I/O, not hardware control.
    # It lives here temporarily because ConfigRepository was inherited from the legacy
    # ConfigurationManager/ChannelConfigurationManager that were on Microscope from the
    # start. Move to a proper application layer when one exists.

    def load_user_profile(self, profile: str) -> None:
        """Load a user profile, switching channel configs and laser AF configs.

        Args:
            profile: Profile name (must exist under user_profiles/).

        Raises:
            ValueError: If profile doesn't exist.
        """
        available = self.config_repo.get_available_profiles()
        if profile not in available:
            raise ValueError(f"Profile '{profile}' not found. Available: {available}")
        self.config_repo.load_profile(profile)
        self._log.info(f"Loaded user profile '{profile}'")
        # Reload laser AF config for the new profile
        if self._laser_af_controller is not None:
            self._laser_af_controller.on_settings_changed()

    def get_available_profiles(self) -> List[str]:
        """Get list of available user profiles."""
        return self.config_repo.get_available_profiles()

    def set_objective(self, objective: str) -> None:
        """Set the current objective lens.

        Args:
            objective: Name of the objective to set as current.

        Raises:
            StageHomingInProgressError: While the stage is homing.
        """
        self._refuse_motion_while_homing()
        self.objective_store.set_current_objective(objective)
        # Reload laser AF config for the new objective
        if self._laser_af_controller is not None:
            self._laser_af_controller.on_settings_changed()

    def set_illumination_intensity(self, channel: str, intensity: float, objective: Optional[str] = None) -> None:
        """Set the illumination intensity for a channel.

        Args:
            channel: Name of the channel.
            intensity: Illumination intensity value.
            objective: Objective name. If None, uses current objective.
        """
        if objective is None:
            objective = self.objective_store.current_objective
        channel_config = self._get_channel_or_raise(objective, channel)
        channel_config.illumination_intensity = intensity
        self.live_controller.set_microscope_mode(channel_config)

    def set_exposure_time(self, channel: str, exposure_time: float, objective: Optional[str] = None) -> None:
        """Set the exposure time for a channel.

        Args:
            channel: Name of the channel.
            exposure_time: Exposure time in milliseconds.
            objective: Objective name. If None, uses current objective.
        """
        if objective is None:
            objective = self.objective_store.current_objective
        channel_config = self._get_channel_or_raise(objective, channel)
        channel_config.exposure_time = exposure_time
        self.live_controller.set_microscope_mode(channel_config)
