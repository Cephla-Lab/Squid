"""Transport-agnostic core service facade over the Microscope stack."""

import dataclasses
import json
import math
import os
import shutil
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional, Tuple

import yaml as _yaml

import squid.logging
from control.acquisition_yaml_loader import fov_pattern_without_gui_controls
from control.startup_homing import ObjectiveNotLoweredError, StageHomingInProgressError, StageHomingRefused
from squid.stage.reservation import StageMotionRefused
from squid_service import faults as F
from squid_service.events import EventBus
from squid_service.gui_bridge import GuiBridge
from squid_service.jobs import JobOutcome, JobResult, JobState, JobStore
from squid_service.methods import MethodRegistry
from squid_service.models import (
    AcquireRequest,
    AcquisitionRequest,
    AutofocusCorrectRequest,
    AutofocusRunRequest,
    DebugSettingsRequest,
    ExposureRequest,
    IntensityRequest,
    LaserAfImageRequest,
    MoveRequest,
    ZMillimeters,
)
from squid_service.state import IDLE_STATES, InstrumentState, StateMachine
from squid_service.timeutil import utc_now_iso
from squid_service.wells import parse_well_names, well_center_mm

API_VERSION = "v1"

# What the service holds the stage as while one of its commands moves it (Microscope.stage_motion): the words another
# owner's refusal reads, as "a stage move from the control server is running" is for the TCP server.
CORE_SERVICE_STAGE_MOVE = "a stage move from the core service is running"
# Who keeps the selected channel's light path awake between illumination on and off (LiveController).
CORE_SERVICE_CHANNEL_HOLDER = "core_service"
# One starter of runs at a time (MultiPointController.reserve_starts): the name the service starts under, and what a
# start from anyone else is told while the microscope is reserved over the API, or while it is initialized there.
CORE_SERVICE_STARTER = "core_service"
RESERVED_OVER_THE_API = (
    "the microscope is reserved over the API (released there, or taken back in Squid's window, it starts runs again)"
)
INITIALIZED_OVER_THE_API = "the microscope is being initialized over the API"
# How long a start waits for the thread of a run that has reported its end (see _let_the_ended_run_leave).
RUN_THREAD_LEAVE_TIMEOUT_S = 30.0


class _FocusPlane:
    """The plane through three [x_mm, y_mm, z_mm] points, in the form the acquisition controller reads a focus
    surface in: when a run starts it asks interpolate() for the Z of every FOV."""

    def __init__(self, points):
        self._points = [tuple(float(v) for v in point) for point in points]

    def interpolate(self, x, y, region_id=None) -> float:
        from control.utils import interpolate_plane

        return interpolate_plane(*self._points, (x, y))


class SquidCoreService:
    def __init__(
        self,
        microscope,
        multipoint_controller=None,
        scan_coordinates=None,
        gui_bridge: Optional[GuiBridge] = None,
        simulation: bool = False,
        initial_state: InstrumentState = InstrumentState.INITIALIZED,
        job_persist_path: Optional[Path] = None,
        methods_dir: Optional[Path] = None,
    ):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._microscope = microscope
        self._mpc = multipoint_controller
        self._scan_coordinates = scan_coordinates
        self._gui_bridge = gui_bridge or GuiBridge(None)
        self._simulation = simulation
        self.events = EventBus()
        self.fault_log = F.FaultLog()
        self.jobs = JobStore(persist_path=job_persist_path)
        self.methods = MethodRegistry(methods_dir) if methods_dir is not None else None
        self._state = StateMachine(initial_state, on_transition=self._on_state_changed)
        self._command_lock = threading.Lock()
        # The thread of the command that holds the lock through _exclusive(), None when none does
        self._command_thread: Optional[int] = None
        # An API client has reserved the microscope (reserve / release). The state reads RESERVED only while nothing
        # is under way: a reserved microscope is ACQUIRING during its run, and may be in ERROR.
        self._reserved = False
        self._python_exec_enabled = False
        self._acq_stats = None  # last AcquisitionStats from the worker
        # Per-acquisition observer state (set on start, updated on the worker thread).
        self._api_yaml_data = None
        self._acq_t0 = time.monotonic()
        self._images_seen = 0
        self._last_progress_pub = 0.0
        self._run_saves = True
        # Laser autofocus failures of the time points that ended, and how many ended: the worker counts one time
        # point's failures and starts again from 0 at the next.
        self._af_failures_of_ended_timepoints = 0
        self._timepoints_ended = 0
        # Set by shut_down(), never cleared: the process is ending.
        self._shutting_down = threading.Event()
        if self._mpc is not None:
            self._wrap_controller_callbacks()
        self._gui_bridge.offer_take_back(self.take_back_for_the_window)

    # ---- infrastructure -------------------------------------------------

    @property
    def state(self) -> InstrumentState:
        return self._state.state

    def _on_state_changed(self, old: InstrumentState, new: InstrumentState) -> None:
        self.events.publish("state_changed", {"old": old.value, "new": new.value, "at": utc_now_iso()})

    def _record_fault(self, fault: F.Fault) -> F.Fault:
        stamped = self.fault_log.record(fault)
        self.events.publish("fault", stamped.model_dump())
        return stamped

    def _fail(self, fault: F.Fault):
        raise F.FaultError(self._record_fault(fault))

    @contextmanager
    def _exclusive(self, component: str):
        """Serialize state-changing commands; only allow them while nothing is under way: from INITIALIZED, or from
        RESERVED, which is INITIALIZED with the microscope reserved over the API (spec §3).

        Rejecting every other state (not just BUSY_STATES) is deliberate:
        it keeps moves/imaging/autofocus/acquisitions out of ERROR (URS API-LIFE-003).
        Otherwise ``start_acquisition`` would create a job while in ERROR and then die
        on the illegal ERROR->ACQUIRING transition, orphaning that job behind a raw 500.
        Only ``reset()``/``initialize()`` recover from ERROR, and neither uses this guard.
        """
        self._refuse_when_shutting_down(component)
        if not self._command_lock.acquire(blocking=False):
            self._fail(
                F.make_fault(
                    F.FaultCategory.PROTOCOL,
                    F.PROTOCOL_WRONG_STATE,
                    "Another state-changing command is in flight",
                    component=component,
                    detail={"current_state": self.state.value},
                )
            )
        self._command_thread = threading.get_ident()
        try:
            if self.state not in IDLE_STATES:
                self._fail(
                    F.make_fault(
                        F.FaultCategory.PROTOCOL,
                        F.PROTOCOL_WRONG_STATE,
                        f"Command not allowed while {self.state.value}",
                        component=component,
                        detail={"current_state": self.state.value},
                    )
                )
            yield
        finally:
            self._command_thread = None
            self._command_lock.release()

    def _idle_state(self) -> InstrumentState:
        """The state to go back to when nothing is under way any more."""
        return InstrumentState.RESERVED if self._reserved else InstrumentState.INITIALIZED

    def _wrong_state(self, message: str, component: str = "system") -> F.Fault:
        return F.make_fault(
            F.FaultCategory.PROTOCOL,
            F.PROTOCOL_WRONG_STATE,
            message,
            component=component,
            detail={"current_state": self.state.value},
        )

    # ---- one starter of runs at a time --------------------------------------

    def reserve(self) -> dict:
        """The microscope is the API client's until release(): from now on only the service starts a run.

        With Squid's window the window has the microscope until this call, and start_acquisition() is refused before
        it. From this call on every start from the window's side (a tab's Start, Snap Images, the control server, a
        fluidics imaging step) is refused by the acquisition controller, and the window shows that it is reserved,
        with a button that takes it back. Refused while a run is starting or in progress (it is its starter's), and in
        every state but INITIALIZED. A reservation ends with release(), with the window's button, or with the
        program: not with a run, and not with an error."""
        with self._exclusive("system"):
            if self._reserved:
                return {"state": self.state.value, "no_op": True}
            if self._mpc is not None:
                self._let_the_ended_run_leave()
                refusal = self._mpc.reserve_starts(CORE_SERVICE_STARTER, RESERVED_OVER_THE_API)
                if refusal:
                    self._fail(self._wrong_state(f"Refused: {refusal}"))
            self._reserved = True
            self._state.transition(InstrumentState.RESERVED)
            self._gui_bridge.show_reserved(True)
            return {"state": self.state.value, "no_op": False}

    def release(self) -> dict:
        """Give the microscope back: anyone may start a run again (with a window: the window). Not during a run."""
        released, blocked_by = self._end_the_reservation()
        if blocked_by is not None:
            self._fail(self._wrong_state(f"Release not allowed: {blocked_by}"))
        return {"state": self.state.value, "no_op": not released}

    def take_back_for_the_window(self) -> Optional[str]:
        """The window's "Take back" button: end the reservation. Returns None when the window has the microscope
        again (also when it had it already), else the sentence that tells the person why not. Called on the
        window's thread: it waits for nothing."""
        _, blocked_by = self._end_the_reservation()
        if blocked_by is None:
            return None
        if self.state in (InstrumentState.ACQUIRING, InstrumentState.PROCESSING):
            # The window has no Stop for every run that the API started (a grid has none): name no button
            return (
                "A run that was started over the API is in progress. Take the microscope back when it has ended, or "
                "was stopped over the API."
            )
        return f"The microscope is busy ({blocked_by}). Try again in a moment."

    def _end_the_reservation(self) -> Tuple[bool, Optional[str]]:
        """(True, None) when the reservation was ended, (False, None) when there was none, and (False, what is under
        way) when it must stay: a run, or anything else the reserver started, is not left without its owner."""
        if not self._command_lock.acquire(blocking=False):
            return False, "another command is in flight"
        try:
            if not self._reserved:
                return False, None
            if self.state not in (InstrumentState.RESERVED, InstrumentState.ERROR):
                return False, f"the state is {self.state.value}"
            if self._mpc is not None:
                self._mpc.release_starts()
            self._reserved = False
            if self.state == InstrumentState.RESERVED:
                self._state.transition(InstrumentState.INITIALIZED)
            self._gui_bridge.show_reserved(False)
            return True, None
        finally:
            self._command_lock.release()

    def _refuse_when_shutting_down(self, component: str) -> None:
        if self._shutting_down.is_set():
            self._fail(
                F.make_fault(
                    F.FaultCategory.PROTOCOL,
                    F.PROTOCOL_WRONG_STATE,
                    "Refused: the service is shutting down",
                    component=component,
                    detail={"current_state": self.state.value},
                )
            )

    def shut_down(self, abort_timeout_s: float = 60.0) -> bool:
        """Take no more commands, stop the run in progress, and return once nothing uses the hardware.

        For the program's end, before the hardware is closed. From the first line on, every command that changes
        something is refused. A command already in flight (a start too) is waited for; a run is asked to stop and
        waited for, up to abort_timeout_s. Returns False when the run did not stop in that time: the hardware may
        still be in use then.
        """
        self._shutting_down.set()
        with self._command_lock:  # the command in flight has returned; no other can follow it
            active = self.jobs.active
            if active is not None:
                self._log.info(f"Shutting down while job {active.job_id} is running: stopping it first")
                self._mpc.request_abort_aquisition()  # controller API is misspelled; do not "fix"
        stopped = active is None or self.jobs.wait(active.job_id, timeout_s=abort_timeout_s)
        if stopped and self.state in (
            InstrumentState.INITIALIZED,
            InstrumentState.RESERVED,
            InstrumentState.ERROR,
            InstrumentState.UNINITIALIZED,
        ):
            self._state.transition(InstrumentState.SHUTTING_DOWN)
        else:
            # No way from this state to SHUTTING_DOWN (a run that did not stop is still ACQUIRING): the refusals above
            # hold all the same.
            why = "" if stopped else f": the run did not stop in {abort_timeout_s:.0f} s"
            self._log.warning(f"Shutting down from {self.state.value}{why}")
        return stopped

    def _stage_refused(self, refusal: StageMotionRefused, component: str) -> F.Fault:
        """Something else drives the stage (an acquisition, a move to or from the loading position or the stay
        there, a home, a control-server move): the command is refused with what holds it, nothing moved."""
        return F.make_fault(
            F.FaultCategory.PROTOCOL,
            F.PROTOCOL_WRONG_STATE,
            str(refusal),
            component=component,
            detail={"current_state": self.state.value, "stage_held_by": refusal.reason},
        )

    @contextmanager
    def _holding_stage(self, component: str, blocking: bool = True):
        """Hold the stage for one command that moves it, as the control server does (_holding_stage there): refused
        while anything else holds it; given back when the command returns, or once the stage reports it stopped for
        a move not waited for (blocking False) or one that raised with its command sent (a timeout leaves the
        controller moving). What can be checked without moving anything is checked before the stage is taken."""
        try:
            hold = self._microscope.stage_motion.take(CORE_SERVICE_STAGE_MOVE)
        except StageMotionRefused as refusal:
            self._fail(self._stage_refused(refusal, component))
        try:
            yield
        except BaseException:
            self._microscope.release_stage_motion_when_stopped(hold, after_failed_move=True)
            raise
        if blocking:
            hold.release()
        else:
            self._microscope.release_stage_motion_when_stopped(hold)

    def _homing_refused(self, refusal: Exception) -> F.Fault:
        """A home that was refused, or a command the Microscope refuses while the stage is homing."""
        return F.make_fault(
            F.FaultCategory.PROTOCOL,
            F.PROTOCOL_WRONG_STATE,
            str(refusal),
            component="stage",
            detail={"current_state": self.state.value},
        )

    def _home_xyz(self, objective_lowered: bool) -> None:
        """Home X, Y and Z. The Microscope takes the stage for it (its homing claim) and refuses, with nothing moved,
        while anything else drives the stage; on a piezo-only system it refuses every home whose caller does not
        confirm that the objective was lowered by hand (objective_lowered, as the control server's home command
        has it). A refusal is a fault that says why, not a hardware failure."""
        try:
            self._microscope.home_xyz(objective_lowered=objective_lowered)
        except (StageHomingRefused, StageHomingInProgressError) as refusal:
            raise F.FaultError(self._homing_refused(refusal))
        except ObjectiveNotLoweredError as refusal:
            raise F.FaultError(
                F.make_fault(F.FaultCategory.CONFIG, F.CONFIG_CAPABILITY_MISSING, str(refusal), component="stage")
            )

    # ---- system ----------------------------------------------------------

    def status(self) -> dict:
        active = self.jobs.active
        last = self.jobs.last
        latest_fault = self.fault_log.latest
        result = {
            "state": self.state.value,
            "current_job_id": active.job_id if active else None,
            "latest_fault": latest_fault.model_dump() if latest_fault else None,
            "last_acquisition": (
                {
                    "job_id": last.job_id,
                    "outcome": last.outcome.value if last.outcome else None,
                    "completed_at": last.completed_at,
                }
                if last and last.completed_at
                else None
            ),
            "session_id": self.events.session_id,
            "server_time": utc_now_iso(),
        }
        if active is not None:
            result["acquisition"] = active.progress.model_dump()
        return result

    def heartbeat(self) -> dict:
        return {"alive": True, "monotonic_ns": time.monotonic_ns(), "state": self.state.value}

    def _firmware_version_str(self) -> str:
        try:
            firmware_version = self._microscope.low_level_drivers.microcontroller.firmware_version
            return f"{firmware_version[0]}.{firmware_version[1]}"
        except Exception:
            return "unknown"

    def capabilities(self) -> dict:
        from control.utils import get_squid_repo_state_description

        scope = self._microscope
        objective = scope.objective_store.current_objective
        stage_config = scope.stage.get_config()
        channels = scope.live_controller.get_channels(objective) or []
        return {
            "channels": [{"name": ch.name} for ch in channels],
            "objectives": [
                {"name": name, "magnification": info.get("magnification"), "na": info.get("NA")}
                for name, info in scope.objective_store.objectives_dict.items()
            ],
            "current_objective": objective,
            "stage": {
                "x_range_mm": [stage_config.X_AXIS.MIN_POSITION, stage_config.X_AXIS.MAX_POSITION],
                "y_range_mm": [stage_config.Y_AXIS.MIN_POSITION, stage_config.Y_AXIS.MAX_POSITION],
                "z_range_mm": [stage_config.Z_AXIS.MIN_POSITION, stage_config.Z_AXIS.MAX_POSITION],
            },
            "camera": {
                "model": type(scope.camera).__name__,
                "sensor_size_px": list(scope.camera.get_resolution()),
                "pixel_size_um": scope.camera.get_pixel_size_binned_um(),
            },
            "reflection_af_hardware": scope.addons.camera_focus is not None,
            "simulation": self._simulation,
            "api_version": API_VERSION,
            # URS API-DESC-002: surface the same version info as version().
            "software_version": get_squid_repo_state_description(),
            "firmware_version": self._firmware_version_str(),
        }

    def version(self) -> dict:
        from control.utils import get_squid_repo_state_description

        return {
            "software_version": get_squid_repo_state_description(),
            "api_version": API_VERSION,
            "firmware_version": self._firmware_version_str(),
        }

    def sample_formats(self) -> dict:
        """URS API-LAB-001: list every known sample/wellplate format and its layout.

        Mirrors ``control._def.WELLPLATE_FORMAT_SETTINGS`` (populated by
        ``read_sample_formats_csv``/``load_formats``, ~control/_def.py:1128-1170),
        accessed via the module (not a top-level import) so MCP-driven cache
        reloads are reflected without restarting the service.
        """
        import control._def

        return {
            "formats": [
                {
                    "name": name,
                    "rows": settings["rows"],
                    "cols": settings["cols"],
                    "well_spacing_mm": settings["well_spacing_mm"],
                    "well_size_mm": settings["well_size_mm"],
                    "a1_x_mm": settings["a1_x_mm"],
                    "a1_y_mm": settings["a1_y_mm"],
                }
                for name, settings in control._def.WELLPLATE_FORMAT_SETTINGS.items()
            ]
        }

    def initialize(self, home: bool = False, objective_lowered: bool = False) -> dict:
        """Recover to INITIALIZED, verifying read-only subsystem access (URS API-LIFE-002).

        With `home=False` and the instrument already INITIALIZED, this is a
        pure no-op (no probes, no state transition). Otherwise it transitions
        through INITIALIZING, probes stage/camera/mcu, optionally homes, then
        returns to INITIALIZED. A probe failure moves the instrument to ERROR
        and raises a HARDWARE_FAULT naming the failed component.

        Wherever this says INITIALIZED, a microscope that is reserved over the API reads RESERVED. From the first
        probe to the last line nobody else starts a run: one that the window started in between would be under way
        when the state is put back.
        """
        started = time.monotonic()
        self._refuse_when_shutting_down("system")
        if self.state in IDLE_STATES and not home:
            return {
                "state": self.state.value,
                "no_op": True,
                "duration_s": time.monotonic() - started,
                "verified_components": [],
                "home_performed": False,
            }

        if not self._command_lock.acquire(blocking=False):
            self._fail(
                F.make_fault(
                    F.FaultCategory.PROTOCOL,
                    F.PROTOCOL_WRONG_STATE,
                    "Another state-changing command is in flight",
                    component="system",
                    detail={"current_state": self.state.value},
                )
            )
        try:
            if self.state not in IDLE_STATES and self.state != InstrumentState.ERROR:
                self._fail(
                    F.make_fault(
                        F.FaultCategory.PROTOCOL,
                        F.PROTOCOL_WRONG_STATE,
                        f"initialize not allowed from {self.state.value}",
                        detail={"current_state": self.state.value},
                    )
                )
            # A reserved microscope's runs are the service's already
            holds_starts_here = self._mpc is not None and not self._reserved
            if holds_starts_here:
                self._let_the_ended_run_leave()
                refusal = self._mpc.reserve_starts(CORE_SERVICE_STARTER, INITIALIZED_OVER_THE_API)
                if refusal:
                    self._fail(self._wrong_state(f"Refused: {refusal}"))
            try:
                return self._probe_and_home(home, objective_lowered, started)
            finally:
                if holds_starts_here:
                    self._mpc.release_starts()
        finally:
            self._command_lock.release()

    def _probe_and_home(self, home: bool, objective_lowered: bool, started: float) -> dict:
        """initialize()'s work, with the command lock held and nobody else able to start a run."""
        state_before = self.state
        self._state.transition(InstrumentState.INITIALIZING)

        verified_components = []
        probes = (
            ("stage", lambda: self._microscope.stage.get_pos()),
            ("camera", lambda: self._microscope.camera.get_resolution()),
            ("mcu", lambda: self._microscope.low_level_drivers.microcontroller.firmware_version),
        )
        for component, probe in probes:
            try:
                probe()
            except Exception as e:
                self._state.transition(InstrumentState.ERROR)
                self._fail(
                    F.make_fault(
                        F.FaultCategory.HARDWARE_FAULT,
                        F.HARDWARE_FAULT_GENERIC,
                        f"{component} probe failed during initialize: {e}",
                        component=component,
                        detail={"verified_components": list(verified_components)},
                    )
                )
            verified_components.append(component)

        home_performed = False
        if home:
            try:
                self._home_xyz(objective_lowered)
            except F.FaultError as refused:
                # Refused with nothing moved: not a failure of the hardware. The instrument is where it was.
                self._state.transition(state_before)
                raise F.FaultError(self._record_fault(refused.fault))
            except Exception as e:
                self._state.transition(InstrumentState.ERROR)
                self._fail(
                    F.make_fault(
                        F.FaultCategory.HARDWARE_FAULT,
                        F.HARDWARE_FAULT_GENERIC,
                        f"Homing failed during initialize: {e}",
                        component="stage",
                        detail={"verified_components": list(verified_components)},
                    )
                )
            home_performed = True

        self._state.transition(self._idle_state())
        return {
            "state": self.state.value,
            "no_op": False,
            "duration_s": time.monotonic() - started,
            "verified_components": verified_components,
            "home_performed": home_performed,
        }

    def reset(self) -> dict:
        started = time.monotonic()
        self._refuse_when_shutting_down("system")
        if self.state in IDLE_STATES:
            return {"state": self.state.value, "no_op": True, "duration_s": time.monotonic() - started}
        if self.state == InstrumentState.ERROR:
            # With the command lock: a release (or the window's Take back) reads the state and ends the reservation
            # in two steps, and this reads the reservation and sets the state in two. Interleaved, the state read
            # RESERVED with nothing reserved.
            if not self._command_lock.acquire(blocking=False):
                self._fail(self._wrong_state("Another state-changing command is in flight"))
            try:
                if self._mpc is not None and self._mpc.acquisition_in_progress():
                    self._mpc.request_abort_aquisition()  # misspelling is the real API
                self._state.transition(InstrumentState.RECOVERING)
                self._state.transition(self._idle_state())  # a reservation outlives the error
            finally:
                self._command_lock.release()
            return {"state": self.state.value, "no_op": False, "duration_s": time.monotonic() - started}
        self._fail(
            F.make_fault(
                F.FaultCategory.PROTOCOL,
                F.PROTOCOL_WRONG_STATE,
                f"reset not allowed from {self.state.value}",
                detail={"current_state": self.state.value},
            )
        )

    def faults_since(self, seq: int, limit: int = 100) -> dict:
        return {"faults": [f.model_dump() for f in self.fault_log.since(seq, limit)]}

    # ---- motion ----------------------------------------------------------

    def get_position(self) -> dict:
        pos = self._microscope.stage.get_pos()
        return {"x_mm": pos.x_mm, "y_mm": pos.y_mm, "z_mm": pos.z_mm}

    def _check_limits(self, axis: str, target: float) -> None:
        cfg = self._microscope.stage.get_config()
        axis_cfg = {"x": cfg.X_AXIS, "y": cfg.Y_AXIS, "z": cfg.Z_AXIS}[axis]
        if not (axis_cfg.MIN_POSITION <= target <= axis_cfg.MAX_POSITION):
            self._fail(
                F.make_fault(
                    F.FaultCategory.INVALID_PARAM,
                    F.INVALID_PARAM_OUT_OF_RANGE,
                    f"{axis} target {target:.3f} mm outside " f"[{axis_cfg.MIN_POSITION}, {axis_cfg.MAX_POSITION}]",
                    component=f"stage.{axis}",
                    detail={"axis": axis, "target_mm": target},
                )
            )

    def move(self, req: MoveRequest) -> dict:
        with self._exclusive("stage"):
            pos = self._microscope.stage.get_pos()
            if req.mode == "absolute":
                targets = {"x": req.x, "y": req.y, "z": req.z}
            else:
                targets = {
                    "x": pos.x_mm + req.x if req.x is not None else None,
                    "y": pos.y_mm + req.y if req.y is not None else None,
                    "z": pos.z_mm + req.z if req.z is not None else None,
                }
            for axis, target in targets.items():
                if target is not None:
                    self._check_limits(axis, target)
            blocking = req.block_until_complete
            with self._holding_stage("stage", blocking):
                if targets["x"] is not None:
                    self._microscope.move_x_to(targets["x"], blocking=blocking)
                if targets["y"] is not None:
                    self._microscope.move_y_to(targets["y"], blocking=blocking)
                if targets["z"] is not None:
                    self._microscope.move_z_to(targets["z"], blocking=blocking)
            return {"position": self.get_position()}

    def home(self, objective_lowered: bool = False) -> dict:
        with self._exclusive("stage"):
            try:
                self._home_xyz(objective_lowered)
            except F.FaultError as refused:
                raise F.FaultError(self._record_fault(refused.fault))
            return {"homed": True, "position": self.get_position()}

    # ---- imaging ----------------------------------------------------------

    def _channel_or_fail(self, name: str):
        objective = self._microscope.objective_store.current_objective
        channel = self._microscope.live_controller.get_channel_by_name(objective, name)
        if channel is None:
            self._fail(
                F.make_fault(
                    F.FaultCategory.CONFIG,
                    F.CONFIG_UNKNOWN_CHANNEL,
                    f"Channel {name!r} not found for objective {objective!r}",
                    detail={"channel": name, "objective": objective},
                )
            )
        return channel

    def list_channels(self) -> dict:
        objective = self._microscope.objective_store.current_objective
        channels = self._microscope.live_controller.get_channels(objective) or []
        return {
            "objective": objective,
            "channels": [
                {
                    "name": ch.name,
                    "exposure_ms": ch.exposure_time,
                    "intensity": ch.illumination_intensity,
                }
                for ch in channels
            ],
        }

    def select_channel(self, name: str) -> dict:
        with self._exclusive("imaging"):
            channel = self._channel_or_fail(name)
            self._microscope.live_controller.set_microscope_mode(channel)
            return {"channel": name, "objective": self._microscope.objective_store.current_objective}

    def set_exposure(self, req: ExposureRequest) -> dict:
        with self._exclusive("imaging"):
            if req.channel is not None:
                self._channel_or_fail(req.channel)
                self._microscope.set_exposure_time(req.channel, req.exposure_ms)
            else:
                self._microscope.camera.set_exposure_time(req.exposure_ms)
            return {"exposure_ms": req.exposure_ms, "channel": req.channel}

    def set_intensity(self, req: IntensityRequest) -> dict:
        with self._exclusive("imaging"):
            self._channel_or_fail(req.channel)
            self._microscope.set_illumination_intensity(req.channel, req.intensity)
            return {"channel": req.channel, "intensity": req.intensity}

    def illumination(self, on: bool) -> dict:
        with self._exclusive("imaging"):
            live_controller = self._microscope.live_controller
            if on:
                # As the control server does: wakes the line and opens a mechanical shutter, kept until off
                live_controller.hold_current_channel(CORE_SERVICE_CHANNEL_HOLDER)
                live_controller.turn_on_illumination()
            else:
                live_controller.turn_off_illumination()
                live_controller.release_current_channel(CORE_SERVICE_CHANNEL_HOLDER)
            return {"illumination": "on" if on else "off"}

    def get_objectives(self) -> dict:
        store = self._microscope.objective_store
        return {"objectives": list(store.objectives_dict.keys()), "current": store.current_objective}

    def set_objective(self, name: str) -> dict:
        with self._exclusive("imaging"):
            if name not in self._microscope.objective_store.objectives_dict:
                self._fail(
                    F.make_fault(
                        F.FaultCategory.CONFIG,
                        F.CONFIG_UNKNOWN_OBJECTIVE,
                        f"Objective {name!r} not found",
                        detail={"objective": name},
                    )
                )
            changer = self._microscope.addons.objective_changer
            try:
                if changer is None:
                    self._microscope.set_objective(name)
                else:
                    # The changer retracts Z, turns and brings Z back: it drives the stage, so it holds it
                    with self._holding_stage("imaging"):
                        self._microscope.set_objective(name)
                        changer.move_to_objective(name)
            except StageHomingInProgressError as refusal:  # Microscope.set_objective, while the stage is homing
                self._fail(self._homing_refused(refusal))
            return {"objective": name}

    def acquire(self, req: AcquireRequest) -> dict:
        with self._exclusive("imaging"):
            if req.channel is not None:
                channel = self._channel_or_fail(req.channel)
                self._microscope.live_controller.set_microscope_mode(channel)
            try:
                image = self._microscope.acquire_image()
            except RuntimeError as e:
                self._fail(
                    F.make_fault(
                        F.FaultCategory.HARDWARE_TRANSIENT,
                        F.HARDWARE_TRANSIENT_TIMEOUT,
                        f"Image acquisition failed: {e}",
                        recoverable=True,
                        scheduler_action=F.SchedulerAction.RETRY,
                        component="camera",
                    )
                )
            result = {"acquired": True, "shape": list(image.shape), "dtype": str(image.dtype)}
            if req.save_path:
                directory = os.path.dirname(req.save_path) or "."
                if not os.path.isdir(directory) or not os.access(directory, os.W_OK):
                    self._fail(
                        F.make_fault(
                            F.FaultCategory.IO,
                            F.IO_PATH_NOT_WRITABLE,
                            f"Directory not writable: {directory}",
                            detail={"path": req.save_path},
                        )
                    )
                result["saved_to"] = self._microscope.save_image(image, req.save_path)
            return result

    def live(self, start: bool) -> dict:
        with self._exclusive("imaging"):
            if start:
                self._microscope.start_live()
            else:
                self._microscope.stop_live()
            return {"live": start}

    # ---- autofocus ---------------------------------------------------------

    def _require_af_hardware(self) -> None:
        if self._microscope.addons.camera_focus is None:
            self._fail(
                F.make_fault(
                    F.FaultCategory.CONFIG,
                    F.CONFIG_CAPABILITY_MISSING,
                    "No reflection-AF hardware on this instrument",
                    component="autofocus",
                )
            )

    def _af_controller_or_fail(self):
        """Guard used by the reference/correction ops (URS API-AF-002/003):
        hardware must be present and the controller must already be constructed
        and initialized (autofocus_run/perform_laser_af is what lazily builds it).
        """
        self._require_af_hardware()
        controller = self._microscope.laser_autofocus_controller
        if controller is None or not controller.is_initialized:
            self._fail(
                F.make_fault(
                    F.FaultCategory.AUTOFOCUS,
                    F.AUTOFOCUS_NOT_READY,
                    "Laser autofocus controller is not initialized",
                    recoverable=True,
                    scheduler_action=F.SchedulerAction.RETRY,
                    component="autofocus",
                )
            )
        return controller

    def autofocus_status(self) -> dict:
        """URS API-AF-001. `reference_set` mirrors `laser_af_properties.has_reference`,
        the flag `LaserAutofocusController.set_reference()` sets to True and which
        `move_to_target()` itself checks before running - i.e. the controller's own
        notion of "a reference is usable", as opposed to the raw `reference_crop`
        ndarray it also stores (which is an implementation detail used only for the
        cross-correlation alignment check).
        """
        controller = self._microscope.laser_autofocus_controller
        available = self._microscope.addons.camera_focus is not None
        initialized = bool(controller.is_initialized) if controller is not None else False
        reference_set = bool(controller.laser_af_properties.has_reference) if controller is not None else False

        if not available:
            readiness = "NO_HARDWARE"
        elif not initialized:
            readiness = "NOT_INITIALIZED"
        elif not reference_set:
            readiness = "NO_REFERENCE"
        else:
            readiness = "OK"

        return {
            "available": available,
            "initialized": initialized,
            "reference_set": reference_set,
            "readiness": readiness,
        }

    def autofocus_run(self, req: AutofocusRunRequest) -> dict:
        with self._exclusive("autofocus"):
            self._require_af_hardware()
            if self._microscope.laser_autofocus_controller is not None:
                # Built already (perform_laser_af builds it otherwise): not ready is known before the stage is taken
                self._af_controller_or_fail()
            try:
                with self._holding_stage("autofocus"):  # the autofocus moves Z
                    ok = self._microscope.perform_laser_af(req.target_um)
            except RuntimeError as e:
                self._fail(
                    F.make_fault(
                        F.FaultCategory.AUTOFOCUS,
                        F.AUTOFOCUS_NOT_READY,
                        str(e),
                        recoverable=True,
                        scheduler_action=F.SchedulerAction.RETRY,
                        component="autofocus",
                    )
                )
            if not ok:
                self._fail(
                    F.make_fault(
                        F.FaultCategory.AUTOFOCUS,
                        F.AUTOFOCUS_FAILURE,
                        "Reflection autofocus did not converge",
                        recoverable=True,
                        scheduler_action=F.SchedulerAction.RETRY,
                        component="autofocus",
                    )
                )
            return {"autofocus": "ok", "position": self.get_position()}

    def autofocus_store_reference(self) -> dict:
        """URS API-AF-002: capture the current laser spot as the new reference."""
        with self._exclusive("autofocus"):
            controller = self._af_controller_or_fail()
            reference_set = controller.set_reference()
            return {"reference_set": bool(reference_set)}

    def autofocus_correct(self, req: AutofocusCorrectRequest) -> dict:
        """URS API-AF-003: measure drift from the stored reference and correct it
        if it's within `threshold_um`; otherwise report it without moving so the
        caller can decide (e.g. re-run initialize_auto/set_reference).
        """
        with self._exclusive("autofocus"):
            controller = self._af_controller_or_fail()
            displacement_um = controller.measure_displacement()
            if math.isnan(displacement_um):
                self._fail(
                    F.make_fault(
                        F.FaultCategory.AUTOFOCUS,
                        F.AUTOFOCUS_FAILURE,
                        "Failed to measure laser AF displacement",
                        recoverable=True,
                        scheduler_action=F.SchedulerAction.RETRY,
                        component="autofocus",
                    )
                )
            if abs(displacement_um) > req.threshold_um:
                return {"corrected": False, "displacement_um": displacement_um}
            # move_to_target refuses (returns False) when the correction would exceed
            # the laser-AF operating range; don't set a new reference off an unmoved
            # stage and don't report success.
            with self._holding_stage("autofocus"):
                moved = controller.move_to_target(0.0)
            if not moved:
                return {
                    "corrected": False,
                    "displacement_um": displacement_um,
                    "reason": "displacement exceeds laser AF operating range",
                }
            controller.set_reference()
            return {"corrected": True, "displacement_um": displacement_um}

    def autofocus_acquire_image(self, req: LaserAfImageRequest) -> dict:
        """Restores the legacy TCP `_cmd_acquire_laser_af_image`: grab a frame
        from the laser-AF camera, either the most recently captured frame
        (`use_last_frame=True`, the default) or a freshly triggered one, with
        the same optional TIFF/npy save behavior as `acquire()`.
        """
        with self._exclusive("autofocus"):
            self._require_af_hardware()
            camera_focus = self._microscope.addons.camera_focus

            import numpy as np

            if req.use_last_frame:
                frame = getattr(camera_focus, "_current_frame", None)
                if frame is None:
                    self._fail(
                        F.make_fault(
                            F.FaultCategory.AUTOFOCUS,
                            F.AUTOFOCUS_NOT_READY,
                            "no frame captured yet; start the AF camera stream or set use_last_frame=false",
                            recoverable=True,
                            scheduler_action=F.SchedulerAction.RETRY,
                            component="autofocus",
                        )
                    )
                image = np.squeeze(frame.frame)
            else:
                camera_focus.send_trigger()
                try:
                    image = camera_focus.read_frame()
                except RuntimeError as e:
                    image = None
                    error = e
                else:
                    error = None
                if image is None:
                    self._fail(
                        F.make_fault(
                            F.FaultCategory.HARDWARE_TRANSIENT,
                            F.HARDWARE_TRANSIENT_TIMEOUT,
                            f"Laser AF frame capture failed{f': {error}' if error else ''}",
                            recoverable=True,
                            scheduler_action=F.SchedulerAction.RETRY,
                            component="autofocus.camera",
                        )
                    )

            result = {
                "acquired": True,
                "used_last_frame": req.use_last_frame,
                "shape": list(image.shape),
                "dtype": str(image.dtype),
            }
            if req.save_path:
                directory = os.path.dirname(req.save_path) or "."
                if not os.path.isdir(directory) or not os.access(directory, os.W_OK):
                    self._fail(
                        F.make_fault(
                            F.FaultCategory.IO,
                            F.IO_PATH_NOT_WRITABLE,
                            f"Directory not writable: {directory}",
                            detail={"path": req.save_path},
                        )
                    )
                try:
                    import tifffile

                    tifffile.imwrite(req.save_path, image)
                    result["saved_to"] = req.save_path
                except ImportError:
                    np.save(req.save_path, image)
                    result["saved_to"] = req.save_path + ".npy"
            return result

    # ---- acquisitions ------------------------------------------------------

    _REASON_TO_OUTCOME = {
        "completed": JobOutcome.SUCCESS,
        "user_abort": JobOutcome.ABORTED,
        "error": JobOutcome.FAILURE,
        "completed_with_errors": JobOutcome.PARTIAL,
    }

    def _wrap_controller_callbacks(self) -> None:
        """Chain our observers onto the controller's callbacks.

        Originals always run first (the GUI keeps working); our handlers never
        propagate exceptions into the acquisition worker. Wrapped ONCE at
        construction: the controller later does its own ``dataclasses.replace``
        of ``signal_acquisition_finished`` at run time, but that copies (and thus
        preserves) our already-chained callbacks.
        """
        original = self._mpc.callbacks

        def chain(first, second):
            def call(*args, **kwargs):
                try:
                    first(*args, **kwargs)
                finally:
                    try:
                        second(*args, **kwargs)
                    except Exception:
                        self._log.exception("core-service acquisition observer failed")

            return call

        self._mpc.callbacks = dataclasses.replace(
            original,
            signal_acquisition_start=chain(original.signal_acquisition_start, self._on_acq_start),
            signal_acquisition_finished=chain(original.signal_acquisition_finished, self._on_acq_finished),
            signal_new_image=chain(original.signal_new_image, self._on_new_image),
            signal_overall_progress=chain(original.signal_overall_progress, self._on_overall_progress),
            signal_timepoint_finished=chain(original.signal_timepoint_finished, self._on_timepoint_finished),
            signal_slack_acquisition_finished=chain(original.signal_slack_acquisition_finished, self._on_acq_stats),
        )

    # -- observers (run on the acquisition worker thread) --

    def _on_acq_start(self, params) -> None:
        if self.state != InstrumentState.ACQUIRING:
            self._state.transition(InstrumentState.ACQUIRING)
        if self.jobs.active is None:
            # GUI-started acquisition: track it so API clients see truthful state/jobs
            self.jobs.create(experiment_id=getattr(params, "experiment_ID", None), origin="gui")
        job = self.jobs.active
        self._acq_t0 = time.monotonic()
        self._images_seen = 0
        self._last_progress_pub = 0.0
        self._run_saves = not params.skip_saving
        self._af_failures_of_ended_timepoints = 0
        self._timepoints_ended = 0
        self.jobs.mark_running(job.job_id)

    def _on_new_image(self, frame, info) -> None:
        job = self.jobs.active
        if job is None:
            return
        self._images_seen += 1
        elapsed = time.monotonic() - self._acq_t0
        self.jobs.update_progress(job.job_id, images_acquired=self._images_seen, elapsed_s=elapsed)
        now = time.monotonic()
        if now - self._last_progress_pub >= 0.5:
            self._last_progress_pub = now
            progress = self.jobs.get(job.job_id).progress
            self.events.publish("progress", {"job_id": job.job_id, **progress.model_dump()})

    def _on_overall_progress(self, update) -> None:
        job = self.jobs.active
        if job is None:
            return
        self.jobs.update_progress(
            job.job_id,
            current_region=update.current_region,
            total_regions=update.total_regions,
            current_timepoint=update.current_timepoint,
            total_timepoints=update.total_timepoints,
        )

    def _on_timepoint_finished(self, time_point: int) -> None:
        """A time point ended: its laser autofocus failures join the job's count. The worker calls this at the end
        of every time point, before it starts the next one's count from 0, with or without Slack."""
        job = self.jobs.active
        if job is None:
            return
        self._af_failures_of_ended_timepoints += self._mpc.multiPointWorker._laser_af_failures
        self._timepoints_ended += 1
        self.jobs.update_progress(job.job_id, af_failures=self._af_failures_of_ended_timepoints)

    def _on_acq_stats(self, stats) -> None:
        self._acq_stats = stats

    def _derive_end_reason(self) -> str:
        """Fallback used by _on_acq_finished when AcquisitionStats never arrived.

        multi_point_worker.py only calls ``signal_slack_acquisition_finished``
        (and ``signal_slack_timepoint_notification``) inside
        ``if self._slack_notifier is not None:`` blocks. With no Slack notifier
        configured -- the default -- ``self._acq_stats`` stays None and the real
        end reason (e.g. "user_abort", "error") never reaches us, so every
        acquisition would otherwise be reported as outcome SUCCESS.

        ``MultiPointWorker._compute_end_reason()`` (control/core/multi_point_worker.py:450)
        is the worker's own authoritative classification: it reads
        ``self._run_state_fatal``, ``self.abort_requested_fn()``, ``self._abort_cause``,
        and ``self._acquisition_error_count`` and returns a string -- no mutation of
        any state, so calling it again here is side-effect-free. It is invoked from
        the ``finally`` block of ``MultiPointWorker.run()`` immediately before that
        same block calls ``self.callbacks.signal_acquisition_finished()``, which is
        what (via the chaining in ``_wrap_controller_callbacks``) eventually calls
        this service's ``_on_acq_finished``. So by the time we get here the worker's
        state is already final, and ``self._mpc.multiPointWorker`` has not yet been
        cleared -- that only happens in ``MultiPointController.close()``, a separate
        shutdown path -- so the reference is still valid.
        """
        worker = getattr(self._mpc, "multiPointWorker", None)
        if worker is not None:
            try:
                return worker._compute_end_reason()
            except Exception:
                self._log.exception("worker._compute_end_reason() failed; falling back")
        return "user_abort" if getattr(self._mpc, "abort_acqusition_requested", False) else "completed"

    def _on_acq_finished(self) -> None:
        job = self.jobs.active
        if job is not None and job.started_at is None and self._an_end_reported_by_someone_else():
            return
        stats = self._acq_stats
        self._acq_stats = None
        yaml_data = getattr(self, "_api_yaml_data", None)
        self._api_yaml_data = None

        # A start that went nowhere (the controller's validation failed, the start was refused because something
        # else holds the stage, or it failed before the worker ran) fires finished WITHOUT start, so the job never
        # reached RUNNING (started_at is None).
        validation_failure = job is not None and job.started_at is None
        # See _derive_end_reason: without a Slack notifier, `stats` stays None
        # even for real runs, so fall back to asking the worker directly. Skip
        # that lookup for a validation failure -- runtime_reason is unused
        # there (that branch hardcodes end_reason="error" below), and
        # multiPointWorker could still reference a *previous* completed run.
        worker = None
        if stats is not None:
            runtime_reason = getattr(stats, "reason", "completed")
        elif validation_failure:
            runtime_reason = "completed"
        else:
            worker = getattr(self._mpc, "multiPointWorker", None)
            runtime_reason = self._derive_end_reason()
        # A runtime "error" drives the instrument to ERROR (URS ERR-STATE-001/002);
        # a pre-start validation failure is recoverable and returns to INITIALIZED.
        go_error = (not validation_failure) and runtime_reason == "error"

        try:
            if self.state == InstrumentState.ACQUIRING:
                self._state.transition(InstrumentState.PROCESSING)
            if self.state == InstrumentState.PROCESSING:
                self._state.transition(InstrumentState.ERROR if go_error else self._idle_state())
        except Exception:
            self._log.exception("state transition on acquisition finish failed")

        if job is None:
            return

        if validation_failure:
            # The controller says why only when it refused the start (what holds the stage, or its start blocker)
            refusal = self._mpc.last_start_refusal
            fault = self._record_fault(
                F.make_fault(
                    F.FaultCategory.ACQUISITION,
                    F.ACQUISITION_START_FAILED,
                    (
                        f"Refused: {refusal}"
                        if refusal
                        else "The acquisition did not start: the controller's validation failed, or the start itself "
                        "did (see the log)"
                    ),
                    terminal=True,
                    component="acquisition",
                )
            )
            completed = self.jobs.complete(job.job_id, JobOutcome.FAILURE, JobResult(end_reason="error"), fault=fault)
        else:
            outcome = self._REASON_TO_OUTCOME.get(runtime_reason, JobOutcome.SUCCESS)
            output_dir = None
            if self._mpc.base_path and self._mpc.experiment_ID:
                output_dir = os.path.join(self._mpc.base_path, self._mpc.experiment_ID)
            if stats is not None:
                errors_encountered = getattr(stats, "errors_encountered", 0)
                images_taken = getattr(stats, "total_images", self._images_seen)
            else:
                # No stats (no Slack notifier): fall back to the worker's own
                # error counter and the service's own per-image counted total.
                errors_encountered = getattr(worker, "_acquisition_error_count", 0)
                images_taken = self._images_seen
            # A run that was told to save nothing wrote nothing, however many images it took
            image_count_written = images_taken if self._run_saves else 0
            result = JobResult(
                output_dir=output_dir,
                image_count_written=image_count_written,
                partial_write=outcome is not JobOutcome.SUCCESS,
                errors_encountered=errors_encountered,
                end_reason=runtime_reason,
            )
            # save_failures mirrors the terminal error count (URS API-POLL-001).
            progress_update = {"save_failures": errors_encountered}
            # The time points that ended are counted already (_on_timepoint_finished). One that was cut short (a
            # stop, an error) never reported its end: its failures are still the worker's count.
            run_worker = self._mpc.multiPointWorker
            if run_worker is not None and run_worker._timepoint_number > self._timepoints_ended:
                progress_update["af_failures"] = self._af_failures_of_ended_timepoints + run_worker._laser_af_failures
            self.jobs.update_progress(job.job_id, **progress_update)
            fault = None
            if go_error:
                fault = self._record_fault(
                    F.make_fault(
                        F.FaultCategory.ACQUISITION,
                        F.ACQUISITION_RUNTIME,
                        "Acquisition failed during the run",
                        terminal=True,
                        component="acquisition",
                    )
                )
            completed = self.jobs.complete(job.job_id, outcome, result, fault=fault)

        if yaml_data is not None:
            self._gui_bridge.set_acquisition_state(yaml_data, running=False)
        self.events.publish(
            "job_completed",
            {
                "job_id": completed.job_id,
                "outcome": completed.outcome.value if completed.outcome else None,
                "completed_at": completed.completed_at,
            },
        )

    def _an_end_reported_by_someone_else(self) -> bool:
        """True when the end that is being reported is not the end of the job that is being started.

        A job that has not started is between its creation and its run, inside the command that starts it, which
        closes it itself when the start goes nowhere. An end reported meanwhile on another thread is the end of a
        start that someone else made and that the controller refused (a start from the window's side while the
        microscope is reserved): closing the job for it would report a run that goes on as failed. The run's own
        thread is the exception: a run that dies before its first step reports its end there."""
        command_thread = self._command_thread
        me = threading.current_thread()
        return command_thread is not None and me.ident != command_thread and me is not self._mpc.thread

    # -- source resolution & checks --

    def _load_yaml_or_fault(self, yaml_path: str):
        from control.acquisition_yaml_loader import parse_acquisition_yaml

        if not yaml_path or not os.path.exists(yaml_path):
            raise F.FaultError(
                F.make_fault(
                    F.FaultCategory.INVALID_PARAM,
                    F.INVALID_PARAM_BAD_VALUE,
                    f"YAML file not found: {yaml_path}",
                    detail={"yaml_path": yaml_path},
                )
            )
        try:
            yaml_data = parse_acquisition_yaml(yaml_path)
            with open(yaml_path, "r", encoding="utf-8") as f:
                raw = _yaml.safe_load(f) or {}
        except F.FaultError:
            raise
        except Exception as e:
            raise F.FaultError(
                F.make_fault(
                    F.FaultCategory.INVALID_PARAM,
                    F.INVALID_PARAM_BAD_VALUE,
                    f"Failed to parse YAML: {e}",
                    detail={"yaml_path": yaml_path},
                )
            )
        return yaml_data, raw

    def _resolve_yaml_path(self, req: AcquisitionRequest) -> str:
        """Resolve a method name to its server-side YAML; a raw yaml_path passes through."""
        if req.method is not None:
            if self.methods is None:
                raise F.FaultError(
                    F.make_fault(
                        F.FaultCategory.CONFIG,
                        F.CONFIG_CAPABILITY_MISSING,
                        "Method registry not attached; cannot run by method name",
                        detail={"method": req.method},
                    )
                )
            return str(self.methods.path_for(req.method))
        return req.yaml_path

    def _output_path_check(self, req: AcquisitionRequest, ctx: dict):
        import control._def

        def check_output_path():
            base = req.overrides.output_path or getattr(control._def, "DEFAULT_SAVING_PATH", None)
            if not base:
                raise F.FaultError(
                    F.make_fault(F.FaultCategory.IO, F.IO_GENERIC, "No output path and no DEFAULT_SAVING_PATH")
                )
            ctx["base_path"] = base
            # The nearest folder that exists, from the full path: "new_output" alone has no folder part to climb to
            probe = os.path.abspath(base)
            while probe and not os.path.isdir(probe):
                parent = os.path.dirname(probe)
                if parent == probe:
                    break
                probe = parent
            if not probe or not os.access(probe, os.W_OK):
                raise F.FaultError(
                    F.make_fault(
                        F.FaultCategory.IO,
                        F.IO_PATH_NOT_WRITABLE,
                        f"Output path not writable: {base}",
                        detail={"output_path": base},
                    )
                )
            ctx["free_bytes"] = shutil.disk_usage(probe).free

        return check_output_path

    def _yaml_checks(self, req: AcquisitionRequest):
        """Ordered (name, callable) checks for a yaml_path/method acquisition.

        Each callable raises FaultError on failure and threads context to later
        checks via the shared ``ctx`` dict."""
        import control._def
        from control.acquisition_yaml_loader import validate_hardware

        ctx = {}

        def check_yaml():
            yaml_path = self._resolve_yaml_path(req)
            ctx["yaml_path"] = yaml_path
            ctx["yaml_data"], ctx["raw"] = self._load_yaml_or_fault(yaml_path)

        def check_widget_type():
            if ctx["yaml_data"].widget_type != "wellplate":
                raise F.FaultError(
                    F.make_fault(
                        F.FaultCategory.INVALID_PARAM,
                        F.INVALID_PARAM_BAD_VALUE,
                        "Only wellplate-mode YAMLs are supported by the API "
                        f"(got widget_type={ctx['yaml_data'].widget_type!r})",
                    )
                )

        def check_hardware():
            try:
                binning = tuple(self._microscope.camera.get_binning())
            except Exception:
                binning = (1, 1)
            piezo = self._microscope.addons.piezo_stage
            validation = validate_hardware(
                ctx["yaml_data"],
                self._microscope.objective_store.current_objective,
                binning,
                piezo_travel_um=piezo.range_um if piezo is not None else None,
            )
            if not validation.is_valid:
                raise F.FaultError(
                    F.make_fault(
                        F.FaultCategory.CONFIG,
                        F.CONFIG_HARDWARE_MISMATCH,
                        f"Hardware configuration mismatch: {validation.message}",
                    )
                )

        def check_channels():
            objective = self._microscope.objective_store.current_objective
            available = {ch.name for ch in (self._microscope.live_controller.get_channels(objective) or [])}
            if not ctx["yaml_data"].channel_names:
                raise F.FaultError(
                    F.make_fault(F.FaultCategory.INVALID_PARAM, F.INVALID_PARAM_BAD_VALUE, "YAML has no channels")
                )
            invalid = [ch for ch in ctx["yaml_data"].channel_names if ch not in available]
            if invalid:
                raise F.FaultError(
                    F.make_fault(
                        F.FaultCategory.CONFIG,
                        F.CONFIG_UNKNOWN_CHANNEL,
                        f"Invalid channels: {invalid}. Available: {sorted(available)}",
                        detail={"invalid": invalid},
                    )
                )

        def check_regions():
            # sample_format override (URS API-LAB-002): validate before any hardware call.
            if req.overrides.sample_format:
                try:
                    control._def.get_wellplate_settings(req.overrides.sample_format)
                except ValueError as e:
                    raise F.FaultError(F.make_fault(F.FaultCategory.INVALID_PARAM, F.INVALID_PARAM_BAD_VALUE, str(e)))
            # Region precedence (URS wells-by-name): overrides.wells -> yaml wells ->
            # yaml regions -> fault. Both wells sources derive X/Y from the plate.
            effective_wells = req.overrides.wells or ctx["yaml_data"].wells
            if effective_wells:
                fmt = req.overrides.sample_format or ctx["raw"].get("sample", {}).get(
                    "wellplate_format", "96 well plate"
                )
                try:
                    for name in parse_well_names(effective_wells):
                        well_center_mm(name, fmt)
                except ValueError as e:
                    raise F.FaultError(F.make_fault(F.FaultCategory.INVALID_PARAM, F.INVALID_PARAM_BAD_VALUE, str(e)))
            elif not ctx["yaml_data"].wellplate_regions:
                raise F.FaultError(
                    F.make_fault(
                        F.FaultCategory.INVALID_PARAM,
                        F.INVALID_PARAM_BAD_VALUE,
                        "No regions in YAML and no wells override provided",
                    )
                )

        def check_well_z_offsets():
            offsets = ctx["yaml_data"].well_z_offsets_um
            if not offsets:
                return
            # Offsets are displacements from the laser-AF reference plane, so laser AF must run.
            # Read the effective flag the same way the z_reference check does (yaml base with
            # request overrides applied); here "reflection" is the laser-AF flag.
            laser_af, _contrast = self._effective_af_flags(req, ctx["yaml_data"].laser_af, ctx["yaml_data"].contrast_af)
            if not laser_af:
                raise F.FaultError(
                    F.make_fault(
                        F.FaultCategory.INVALID_PARAM,
                        F.INVALID_PARAM_BAD_VALUE,
                        "well_z_offsets_um requires autofocus.laser_af "
                        "(offsets are relative to the laser-AF reference plane)",
                        component="well_z_offsets_um",
                    )
                )
            # Every entry ("default" too) against the range of the laser autofocus the run will use.
            controller = self._mpc.laserAutoFocusController
            if controller is None:
                raise F.FaultError(
                    F.make_fault(
                        F.FaultCategory.AUTOFOCUS,
                        F.AUTOFOCUS_NOT_READY,
                        "well_z_offsets_um requires the laser autofocus, which this microscope does not have",
                        component="well_z_offsets_um",
                    )
                )
            af_range = controller.laser_af_properties.laser_af_range
            for well, um in offsets.items():
                if abs(um) > af_range:
                    raise F.FaultError(
                        F.make_fault(
                            F.FaultCategory.INVALID_PARAM,
                            F.INVALID_PARAM_OUT_OF_RANGE,
                            f"well_z_offsets_um[{well!r}] = {um:+.1f} um exceeds laser AF range +/-{af_range} um",
                            component="well_z_offsets_um",
                            detail={"well": well, "offset_um": um, "laser_af_range_um": af_range},
                        )
                    )

        checks = [
            ("yaml", check_yaml),
            ("widget_type", check_widget_type),
            ("hardware", check_hardware),
            ("channels", check_channels),
            ("regions", check_regions),
            # Effective AF flags read lazily from the parsed yaml (ctx populated by
            # check_yaml) so the request-override precedence matches the run.
            (
                "z_reference",
                self._z_reference_check(req, lambda: (ctx["yaml_data"].laser_af, ctx["yaml_data"].contrast_af)),
            ),
            ("well_z_offsets", check_well_z_offsets),
            ("output_path", self._output_path_check(req, ctx)),
        ]
        return checks, ctx

    def _grid_checks(self, req: AcquisitionRequest):
        """Ordered checks for a grid acquisition (URS API-COMPAT-002 parity)."""
        import control._def

        grid = req.grid
        ctx = {}

        def check_channels():
            objective = self._microscope.objective_store.current_objective
            available = {ch.name for ch in (self._microscope.live_controller.get_channels(objective) or [])}
            invalid = [c for c in grid.channels if c not in available]
            if invalid:
                raise F.FaultError(
                    F.make_fault(
                        F.FaultCategory.CONFIG,
                        F.CONFIG_UNKNOWN_CHANNEL,
                        f"Invalid channels: {invalid}. Available: {sorted(available)}",
                        detail={"invalid": invalid},
                    )
                )

        def check_wellplate_format():
            try:
                control._def.get_wellplate_settings(grid.wellplate_format)
            except ValueError as e:
                raise F.FaultError(F.make_fault(F.FaultCategory.INVALID_PARAM, F.INVALID_PARAM_BAD_VALUE, str(e)))

        def check_regions():
            try:
                for name in parse_well_names(grid.wells):
                    well_center_mm(name, grid.wellplate_format)
            except ValueError as e:
                raise F.FaultError(F.make_fault(F.FaultCategory.INVALID_PARAM, F.INVALID_PARAM_BAD_VALUE, str(e)))

        checks = [
            ("channels", check_channels),
            ("wellplate_format", check_wellplate_format),
            ("regions", check_regions),
            # Grid runs carry no AF flags of their own; the base is (False, False) and
            # only request overrides can enable AF for a z_reference="autofocus" run.
            ("z_reference", self._z_reference_check(req, lambda: (False, False))),
            ("output_path", self._output_path_check(req, ctx)),
        ]
        return checks, ctx

    def _acquisition_checks(self, req: AcquisitionRequest):
        if req.grid is not None:
            return self._grid_checks(req)
        return self._yaml_checks(req)

    def _run_checks_report(self, checks, ctx, skip_names=()) -> dict:
        """Run checks, never raising for a check failure; report each as ok/failed/skipped.

        Once the ``yaml`` check fails there is no parsed YAML for the later checks to
        read, so they are reported "skipped" rather than crashing on missing context.
        """
        results = []
        ok = True
        yaml_failed = False
        for name, fn in checks:
            if name in skip_names:
                continue
            if yaml_failed:
                results.append({"name": name, "ok": False, "message": "skipped (yaml check failed)"})
                continue
            try:
                fn()
                results.append({"name": name, "ok": True, "message": ""})
            except F.FaultError as e:
                ok = False
                yaml_failed = yaml_failed or name == "yaml"
                results.append({"name": name, "ok": False, "message": e.fault.message})
            except Exception as e:
                ok = False
                yaml_failed = yaml_failed or name == "yaml"
                results.append({"name": name, "ok": False, "message": str(e)})
        return {"ok": ok, "checks": results, "free_bytes": ctx.get("free_bytes")}

    def preflight(self, req: AcquisitionRequest) -> dict:
        checks, ctx = self._acquisition_checks(req)
        return self._run_checks_report(checks, ctx)

    # -- z-reference policy --

    def _effective_af_flags(self, req: AcquisitionRequest, base_reflection: bool, base_contrast: bool):
        """The (reflection, contrast) AF flags that will actually run, i.e. the yaml/grid
        base with req.autofocus overrides applied (mirrors _apply_autofocus_override)."""
        reflection, contrast = base_reflection, base_contrast
        if req.autofocus:
            if req.autofocus.reflection is not None:
                reflection = req.autofocus.reflection
            if req.autofocus.contrast is not None:
                contrast = req.autofocus.contrast
        return reflection, contrast

    def _z_reference_check(self, req: AcquisitionRequest, base_flags_fn):
        """Build the named ``z_reference`` preflight check for this request.

        ``base_flags_fn`` returns the run's base (reflection, contrast) AF flags; it is
        called lazily so a yaml-backed run can read the parsed flags from ``ctx``.
        """

        def check_z_reference():
            zref = req.z_reference
            if isinstance(zref, ZMillimeters):
                zcfg = self._microscope.stage.get_config().Z_AXIS
                if not (zcfg.MIN_POSITION <= zref.z_mm <= zcfg.MAX_POSITION):
                    raise F.FaultError(
                        F.make_fault(
                            F.FaultCategory.INVALID_PARAM,
                            F.INVALID_PARAM_OUT_OF_RANGE,
                            f"z_reference.z_mm {zref.z_mm} outside stage Z limits "
                            f"[{zcfg.MIN_POSITION}, {zcfg.MAX_POSITION}]",
                            component="stage.z",
                            detail={"z_mm": zref.z_mm, "min": zcfg.MIN_POSITION, "max": zcfg.MAX_POSITION},
                        )
                    )
            elif zref == "autofocus":
                reflection, contrast = self._effective_af_flags(req, *base_flags_fn())
                if not (reflection or contrast):
                    raise F.FaultError(
                        F.make_fault(
                            F.FaultCategory.INVALID_PARAM,
                            F.INVALID_PARAM_BAD_VALUE,
                            "z_reference='autofocus' requires an autofocus mode enabled for this run "
                            "(set autofocus.reflection/contrast or the method's laser_af/contrast_af)",
                            component="z_reference",
                        )
                    )
                if reflection and not self.autofocus_status()["reference_set"]:
                    raise F.FaultError(
                        F.make_fault(
                            F.FaultCategory.AUTOFOCUS,
                            F.AUTOFOCUS_NOT_READY,
                            "z_reference='autofocus' requires a stored reflection-AF reference; "
                            "store one (POST /v1/autofocus/store_reference) before acquiring",
                            component="autofocus",
                        )
                    )
                if not reflection and getattr(self._mpc, "autofocusController", None) is None:
                    raise F.FaultError(
                        F.make_fault(
                            F.FaultCategory.AUTOFOCUS,
                            F.AUTOFOCUS_NOT_READY,
                            "z_reference='autofocus' requires the contrast-autofocus controller, "
                            "which is not attached to this service",
                            component="autofocus",
                        )
                    )
            # "current": nothing to validate; z0 comes from the stage at run start.

        return check_z_reference

    def _resolve_z_reference(self, req: AcquisitionRequest) -> float:
        """Return the Z baseline z0 for this run. z_mm limits are already enforced by
        the ``z_reference`` preflight check that runs before this in start_acquisition."""
        zref = req.z_reference
        if isinstance(zref, ZMillimeters):
            return zref.z_mm
        # "current" and "autofocus" both baseline on the current stage z.
        return self._microscope.stage.get_pos().z_mm

    def _resolve_well_z_offsets(self, well_z_offsets_um, well_names):
        """Map each configured well to its laser-AF target offset (µm from the reference plane).

        Precedence per well: its listed value, else the "default" value if present. Zero and
        absent offsets are omitted so the pushed dict only carries wells that actually deviate
        (an empty dict means every FOV targets the reference plane -- current behavior).
        """
        if not well_z_offsets_um:
            return {}
        default = well_z_offsets_um.get("default")
        out = {}
        for name in well_names:
            value = well_z_offsets_um.get(name, default)
            if value:
                out[name] = float(value)
        return out

    # -- controller configuration --

    def _apply_yaml_settings(self, yaml_data, wells_override, sample_format_override, z0: float) -> None:
        """Regions and every controller field from the parsed YAML, then the API's own rules on top.

        The regions and the controller are set by control.core.acquisition_settings, the one function the control
        server and the fluidics protocol runner use too: a region's saved FOV list wins over its centre, and every
        field a previous run may have left behind is set (z-stack order, piezo range, skip saving, scan mode ...).

        The API's own rules:
        - regions: overrides.wells -> the YAML's wells by name -> the YAML's regions. Wells are placed on
          overrides.sample_format when given, else on the YAML's plate format.
        - the FOVs of a well: the YAML's fov_pattern. "coverage" (and no pattern) is the shared function's own scan
          of a well, with the pattern's scan size, overlap and shape. For the other patterns each well's FOVs are
          made here (_pattern_fovs) and handed on as that region's FOV list, the form a saved FOV list has.
        - Z is the request's (z_reference), never the file's: the run starts from the baseline z0 whatever Z-range
          the YAML was saved with, a FOV list keeps its X and Y only (with a Z of its own the worker would move
          each FOV to that Z), and a region with no Z of its own is recorded at z0.
        - z_plan "points" is the one Z a file does give: see _z_plan_plane.
        """
        from control.core.acquisition_settings import apply_acquisition_settings

        effective_wells = wells_override or yaml_data.wells
        regions = yaml_data.wellplate_regions or []
        data = dataclasses.replace(
            yaml_data,
            wellplate_regions=[
                {**region, "fovs": [list(fov[:2]) for fov in region["fovs"]]} if region.get("fovs") else region
                for region in regions
            ],
        )
        if sample_format_override:
            data = dataclasses.replace(data, wellplate_format=sample_format_override)
        pattern = yaml_data.fov_pattern if effective_wells else None
        pattern_well_centers = {}
        try:
            # The wells as single names, in the form this API reads them ("A01" is A1): the regions are named so.
            wells = ",".join(parse_well_names(effective_wells)) if effective_wells else None
            if pattern is not None and pattern["type"] == "coverage":
                data = dataclasses.replace(
                    data,
                    scan_size_mm=pattern["scan_size_mm"] or data.scan_size_mm,
                    overlap_percent=pattern["overlap_percent"],
                    scan_shape=pattern["shape"] or data.scan_shape,
                )
            elif pattern is not None:
                plate_format = data.wellplate_format or "96 well plate"
                pattern_well_centers = {name: well_center_mm(name, plate_format) for name in wells.split(",")}
                data = dataclasses.replace(
                    data,
                    wellplate_regions=[
                        {
                            "name": name,
                            "fovs": self._pattern_fovs(pattern, name, center, plate_format),
                            "shape": "Square",
                        }
                        for name, center in pattern_well_centers.items()
                    ],
                    overlap_percent=pattern.get("overlap_percent", data.overlap_percent),
                )
                wells = None  # each well is now a region with its FOV list
            apply_acquisition_settings(self._mpc, self._scan_coordinates, self._microscope, data, wells=wells)
        except ValueError as e:
            self._fail(F.make_fault(F.FaultCategory.INVALID_PARAM, F.INVALID_PARAM_BAD_VALUE, str(e)))

        centers = self._scan_coordinates.region_centers
        if pattern_well_centers:
            # A region made from a FOV list is centred on its FOVs: a well is recorded at its own centre
            for name, (x, y) in pattern_well_centers.items():
                centers[name] = [x, y, z0]
        elif effective_wells:
            for center in centers.values():
                center[2] = z0
        else:
            for region in regions:
                center = region.get("center_mm")
                if not region.get("fovs") and (center is None or len(center) < 3):
                    centers[region.get("name", "region")][2] = z0
        self._reset_z_range_and_focus_map(z0, yaml_data.nz, yaml_data.delta_z_um)

    def _pattern_fovs(self, pattern, well: str, center, plate_format: str) -> list:
        """The [x, y] of each FOV of one well for a centered_grid, grid_subset or random fov_pattern.

        X and Y only: the FOVs of a pattern start at the run's Z as the FOVs of a coverage scan do.
        """
        if pattern["type"] == "random":
            return self._random_fovs(pattern, well, center, plate_format)
        # The grid is ScanCoordinates' own (the FOV size, the step from the overlap, the rows' order), made on one
        # that holds nothing else: the run's regions are built only by the shared function.
        from control.core.scan_coordinates import ScanCoordinates

        shared = self._scan_coordinates
        grid = ScanCoordinates(shared.objectiveStore, shared.stage, shared.camera)
        # A grid_subset names its tiles [row, col] in a grid whose rows all run the same way (the plate view's
        # order); a centered_grid is imaged in the order the scan is set to.
        grid.fov_pattern = "Unidirectional" if pattern["type"] == "grid_subset" else shared.fov_pattern
        grid.add_flexible_region(
            region_id=well,
            center_x=center[0],
            center_y=center[1],
            center_z=0.0,
            Nx=pattern["nx"],
            Ny=pattern["ny"],
            overlap_percent=pattern["overlap_percent"],
        )
        fovs = [[x, y] for x, y, _ in grid.region_fov_coordinates[well]]
        if pattern["type"] == "centered_grid":
            return fovs  # without the FOVs the stage cannot reach, as a coverage scan is
        expected = pattern["nx"] * pattern["ny"]
        if len(fovs) != expected:
            # FOVs outside the stage's travel were left out: the tiles' places in the list would be wrong
            self._fail(
                F.make_fault(
                    F.FaultCategory.INVALID_PARAM,
                    F.INVALID_PARAM_OUT_OF_RANGE,
                    f"grid_subset for well {well}: grid clipped by stage limits "
                    f"({len(fovs)}/{expected} FOVs reachable); move the region or shrink the grid",
                    detail={"well": well},
                )
            )
        return [fovs[i] for i in sorted(row * pattern["nx"] + col for row, col in pattern["tiles"])]

    def _random_fovs(self, pattern, well: str, center, plate_format: str) -> list:
        """n_fovs points drawn evenly from the circle of the well a whole FOV fits in.

        With a seed the points of a well are the same at every run and differ from well to well: the generator is
        seeded with sha256(f"{seed}:{well}") (hash() differs from process to process). Without one they differ at
        every run.
        """
        import hashlib
        import random

        import control._def

        shared = self._scan_coordinates
        fov_mm = shared.objectiveStore.get_pixel_size_factor() * shared.camera.get_fov_size_mm()
        well_size_mm = control._def.get_wellplate_settings(plate_format)["well_size_mm"]
        usable_radius = well_size_mm / 2.0 - fov_mm / 2.0
        if usable_radius <= 0:
            self._fail(
                F.make_fault(
                    F.FaultCategory.INVALID_PARAM,
                    F.INVALID_PARAM_OUT_OF_RANGE,
                    f"random fov_pattern: FOV ({fov_mm:.3f} mm) does not fit in a {well_size_mm} mm well",
                    detail={"well": well},
                )
            )
        seed = pattern["seed"]
        if seed is None:
            rng = random.Random()
        else:
            digest = hashlib.sha256(f"{seed}:{well}".encode()).digest()
            rng = random.Random(int.from_bytes(digest[:8], "big"))
        fovs = []
        while len(fovs) < pattern["n_fovs"]:
            dx = rng.uniform(-usable_radius, usable_radius)
            dy = rng.uniform(-usable_radius, usable_radius)
            if dx * dx + dy * dy <= usable_radius * usable_radius:
                fovs.append([center[0] + dx, center[1] + dy])
        return fovs

    def _z_plan_plane(self, points) -> _FocusPlane:
        """z_plan "points": every FOV starts at its Z on the plane through the three points, so that on a tilted
        plate each FOV is within the autofocus' range before it runs.

        The one Z a file gives the stage, so the Z of every FOV of the regions just built is checked here against
        the stage's Z limits. The plane is the run's: start_acquisition hands it to the controller as its focus
        surface for that one start. The run reads each FOV's Z from it once it holds the stage, into its own copy
        of the coordinates, and the worker moves there. Nothing moves before the run.
        """
        plane = _FocusPlane(points)
        z_axis = self._microscope.stage.get_config().Z_AXIS
        for name, fovs in self._scan_coordinates.region_fov_coordinates.items():
            for fov in fovs:
                z = plane.interpolate(fov[0], fov[1])
                if not (z_axis.MIN_POSITION <= z <= z_axis.MAX_POSITION):
                    self._fail(
                        F.make_fault(
                            F.FaultCategory.INVALID_PARAM,
                            F.INVALID_PARAM_OUT_OF_RANGE,
                            f"z_plan puts the FOV at ({fov[0]:.3f}, {fov[1]:.3f}) mm of {name} at z = {z:.3f} mm, "
                            f"outside [{z_axis.MIN_POSITION}, {z_axis.MAX_POSITION}]",
                            component="z_plan",
                            detail={"region": name, "z_mm": z},
                        )
                    )
        return plane

    def _configure_grid_regions(self, grid, z0: float) -> None:
        sc = self._scan_coordinates
        sc.clear_regions()
        for name in parse_well_names(grid.wells):
            x, y = well_center_mm(name, grid.wellplate_format)
            sc.add_flexible_region(
                region_id=name,
                center_x=x,
                center_y=y,
                center_z=z0,
                Nx=grid.nx,
                Ny=grid.ny,
                overlap_percent=grid.overlap_percent,
            )
        sc.sort_coordinates()

    def _reset_z_range_and_focus_map(self, z0: float, nz: int, delta_z_um: float) -> None:
        """Set z_range from the resolved baseline z0 and clear focus-map state.

        Mirrors the GUI's pre-run path (widgets.py toggle_acquisition ~6472-6487): the
        GUI ALWAYS sets z_range = (baseline_z, baseline_z + span) regardless of
        z_stacking_config -- i.e. z_range[0] is the baseline and the FROM CENTER / FROM
        TOP shifts are performed by the worker at run time (multi_point_worker.py:
        initialize_z_stack moves to z_range[0]; prepare_z_stack / move_z_back_after_stack
        do the FROM CENTER half-stack shift per FOV). So we deliberately do NOT pre-shift
        z_range for FROM CENTER here -- that would double-shift. The caller sets the
        controller's z_stacking_config so the worker applies the shift.

        MultiPointController.run_acquisition only derives z_range when it is None
        (multi_point_controller.py:701), so without this the first run's range would
        leak into every later API run. The GUI likewise always calls set_z_range and
        set_focus_map(None) before starting; the API exposes no focus-map option, so
        we clear focus_map/gen_focus_map/use_manual_focus_map outright to prevent a
        stale focus map from a GUI session from bleeding into an API acquisition.
        """
        self._mpc.set_z_range(z0, z0 + delta_z_um / 1000.0 * (nz - 1))
        self._mpc.set_focus_map(None)
        self._mpc.gen_focus_map = False
        self._mpc.use_manual_focus_map = False

    def _configure_grid_controller(self, grid, z0: float) -> None:
        import control._def

        self._mpc.set_NX(1)
        self._mpc.set_NY(1)
        self._mpc.set_NZ(1)
        self._mpc.set_deltaZ(1.0)
        self._mpc.set_Nt(1)
        self._mpc.set_deltat(0.0)
        # A single plane with no autofocus: reset what a previous run may have left behind
        self._mpc.set_af_flag(False)
        self._mpc.set_reflection_af_flag(False)
        self._mpc.set_laser_af_per_stack(False)
        self._mpc.set_use_piezo(False)
        self._mpc.set_piezo_z_range_um(None)
        self._mpc.set_z_stacking_config(control._def.Z_STACKING_CONFIG)
        self._mpc.set_z_stack_order(control._def.Z_STACK_ORDER)
        self._mpc.set_region_laser_af_offsets({})
        # What a grid request does not name is not kept from the run before either: a grid run saves its images
        # (with "skip saving" kept it reports them written with none on the disk), and it is a run of wells picked
        # by name, as the wellplate tab's Select Wells is.
        self._mpc.set_skip_saving(False)
        self._mpc.set_widget_type("wellplate")
        self._mpc.set_xy_mode("Select Wells")
        self._mpc.set_scan_size(0.0)
        self._mpc.set_overlap_percent(float(grid.overlap_percent))
        self._mpc.set_selected_configurations(grid.channels)
        self._reset_z_range_and_focus_map(z0, 1, 0.0)  # grid mode: single z plane -> (z0, z0)

    def _apply_autofocus_override(self, req: AcquisitionRequest) -> None:
        """URS API-ACQ-003: request overrides beat both YAML and grid defaults."""
        if req.autofocus:
            if req.autofocus.reflection is not None:
                self._mpc.set_reflection_af_flag(req.autofocus.reflection)
            if req.autofocus.contrast is not None:
                self._mpc.set_af_flag(req.autofocus.contrast)

    def _write_api_request_json(self, req: AcquisitionRequest, output_dir: str, source: str) -> None:
        """URS ERR-OBS-003/005: persist the originating request alongside the data.
        Log-and-continue on failure so a write hiccup never blocks acquisition."""
        try:
            payload = {
                "operator": req.operator,
                "scheduler_job_id": req.scheduler_job_id,
                "experiment_id": self._mpc.experiment_ID,
                "source": source,
                "api_version": API_VERSION,
                "software_version": self.version().get("software_version"),
                "firmware_version": self._firmware_version_str(),
                "accepted_at": utc_now_iso(),
            }
            os.makedirs(output_dir, exist_ok=True)
            with open(os.path.join(output_dir, "api_request.json"), "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except Exception as e:
            self._log.warning(f"Could not write api_request.json: {e}")

    # -- start / jobs --

    def start_acquisition(self, req: AcquisitionRequest) -> dict:
        if self._mpc is None or self._scan_coordinates is None:
            self._fail(
                F.make_fault(
                    F.FaultCategory.CONFIG,
                    F.CONFIG_CAPABILITY_MISSING,
                    "Acquisition controller not attached to the core service",
                )
            )
        with self._exclusive("acquisition"):
            if self._gui_bridge.has_gui and not self._reserved:
                # One starter at a time. Refused before anything is read or changed: the regions, the controller's
                # settings and the tab's controls are the window's.
                self._fail(
                    self._wrong_state(
                        "Refused: Squid's window has the microscope. Reserve it first (POST /v1/system/reserve); "
                        "from then on runs are started over the API, until it is released or taken back in the window",
                        component="acquisition",
                    )
                )
            self._let_the_ended_run_leave()
            if self._mpc.acquisition_in_progress():
                self._fail(
                    F.make_fault(
                        F.FaultCategory.PROTOCOL,
                        F.PROTOCOL_WRONG_STATE,
                        "Acquisition already in progress",
                        detail={"current_state": self.state.value},
                    )
                )
            # The early answer, before the regions, the controller's settings and the experiment are replaced:
            # refused while anything holds the stage. run_acquisition() takes the stage itself, in one step.
            holder = self._microscope.stage_motion.holder
            if holder:
                self._fail(self._stage_refused(StageMotionRefused(holder), "acquisition"))
            checks, ctx = self._acquisition_checks(req)
            try:
                for _, fn in checks:
                    fn()
            except F.FaultError as e:
                raise F.FaultError(self._record_fault(e.fault))
            base_path = ctx["base_path"]

            # Resolve the Z baseline z0 for this run (z_reference policy). z_mm limits
            # were already enforced by the z_reference check above.
            z0 = self._resolve_z_reference(req)
            # From here until the run's thread is alive the shared regions are this start's: the window's tab that
            # follows the stage must not put its own grid there in between.
            with self._gui_bridge.scan_regions_held():
                if req.grid is not None:
                    grid = req.grid
                    self._configure_grid_regions(grid, z0)
                    self._configure_grid_controller(grid, z0)
                    channel_count = len(grid.channels)
                    nz, nt = 1, 1
                    source = "grid"
                    yaml_data = None
                    # A grid request is wells with a centred grid in each: its acquisition.yaml says so (schema v2)
                    run_fov_pattern = {
                        "type": "centered_grid",
                        "nx": grid.nx,
                        "ny": grid.ny,
                        "overlap_percent": grid.overlap_percent,
                    }
                    run_laser_af_offsets = {}
                    run_focus_plane = None
                    run_finds_focus_plane = False
                else:
                    yaml_data = ctx["yaml_data"]
                    # The tab's controls first, and waited for: loading the file there rebuilds the shared regions from
                    # the controls, so it must have ended before the regions are built from the file here. Not for a
                    # FOV pattern the tab has no controls for: it would answer with a message box, and this start
                    # would wait until someone closed it. The tab then keeps what it showed.
                    if fov_pattern_without_gui_controls(yaml_data) is None:
                        self._gui_bridge.sync_yaml_to_widgets(yaml_data, ctx["yaml_path"])
                    self._apply_yaml_settings(yaml_data, req.overrides.wells, req.overrides.sample_format, z0)
                    channel_count = len(yaml_data.channel_names)
                    nz, nt = yaml_data.nz, yaml_data.nt
                    source = req.method if req.method is not None else req.yaml_path
                    # The schema v2 fields that are the run's own: the pattern its wells were filled with, each
                    # region's offset of the laser autofocus target, and the z_plan (its plane, or "generate")
                    run_fov_pattern = yaml_data.fov_pattern if (req.overrides.wells or yaml_data.wells) else None
                    run_laser_af_offsets = self._resolve_well_z_offsets(
                        yaml_data.well_z_offsets_um, list(self._scan_coordinates.region_centers)
                    )
                    z_plan = yaml_data.z_plan or {"points": None, "generate": False}
                    run_focus_plane = self._z_plan_plane(z_plan["points"]) if z_plan["points"] else None
                    run_finds_focus_plane = z_plan["generate"]

                self._apply_autofocus_override(req)
                self._mpc.set_base_path(base_path)
                self._mpc.start_new_experiment(req.experiment_id or "api_acquisition")
                output_dir = os.path.join(base_path, self._mpc.experiment_ID)
                self._write_api_request_json(req, output_dir, source)

                total_fovs = sum(len(v) for v in self._scan_coordinates.region_fov_coordinates.values())
                total_images = total_fovs * channel_count * nz * nt
                job = self.jobs.create(
                    experiment_id=self._mpc.experiment_ID,
                    origin="api",
                    expected_total_images=total_images,
                    expected_total_regions=len(self._scan_coordinates.region_fov_coordinates),
                    expected_total_timepoints=nt,
                    operator=req.operator,
                    scheduler_job_id=req.scheduler_job_id,
                )
                self._api_yaml_data = yaml_data
                if yaml_data is not None:
                    self._gui_bridge.set_acquisition_state(yaml_data, running=True)
                self._state.transition(InstrumentState.ACQUIRING)
                # Handed over last, as the window does with its offsets: the controller gives each of these to the run
                # it starts next and forgets it, so a start that failed above has left none behind for a later run.
                self._mpc.set_fov_pattern(run_fov_pattern)
                self._mpc.set_region_laser_af_offsets(run_laser_af_offsets)
                self._mpc.set_focus_plane_for_next_run(run_finds_focus_plane)
                # The controller keeps a focus surface until it is given another, so the z_plan's plane is taken back
                # below: run_acquisition() has read every FOV's Z from it before it returns.
                self._mpc.set_focus_map(run_focus_plane)
                try:
                    started = self._mpc.run_acquisition(starter=CORE_SERVICE_STARTER)
                except Exception as e:
                    self._close_unstarted_job(job.job_id)
                    fault = self._record_fault(
                        F.make_fault(
                            F.FaultCategory.ACQUISITION,
                            F.ACQUISITION_START_FAILED,
                            f"Failed to start acquisition: {e}",
                            terminal=True,
                            component="acquisition",
                        )
                    )
                    self.jobs.complete(job.job_id, JobOutcome.FAILURE, JobResult(end_reason="error"), fault=fault)
                    raise F.FaultError(fault)
                finally:
                    self._mpc.set_focus_map(None)
            if not started:
                # Refused, or not valid for the controller: the job is accepted and ends as FAILURE with the
                # fault that says why, as a start that failed the controller's validation always has here.
                self._close_unstarted_job(job.job_id)
            return {
                "job_id": job.job_id,
                "kind": "acquisition",
                "experiment_id": self._mpc.experiment_ID,
                "expected_fov_count": total_fovs,
                "expected_image_count": total_images,
                "output_dir": output_dir,
                "accepted_at": job.accepted_at,
            }

    def _let_the_ended_run_leave(self) -> None:
        """Wait for the thread of a run that has reported its end.

        A run gives the stage back and reports its end (its job reads COMPLETED, the state INITIALIZED) a moment
        before its thread has told the GUI and closed the run's own log. A client that starts the next run in that
        moment is not answered "Acquisition already in progress": the start waits for the thread, which must be gone
        before the next run opens its log. A run that has not reported its end holds the stage: it is not waited
        for, and the start is refused as before.
        """
        thread = self._mpc.thread
        if thread is not None and self._microscope.stage_motion.holder is None:
            thread.join(timeout=RUN_THREAD_LEAVE_TIMEOUT_S)

    def _close_unstarted_job(self, job_id: str) -> None:
        """After a start that went nowhere. The controller reports the end of such a start itself
        (_on_acq_finished: the job closed as failed, the state and the GUI put back), but not while another
        acquisition holds the stage (that one reports its own end) and not when the start raised before it prepared
        anything. Then nothing has closed the job, and it is closed here in the same way."""
        if self.jobs.get(job_id).state != JobState.COMPLETED:
            self._on_acq_finished()

    def get_job(self, job_id: str) -> dict:
        job = self.jobs.get(job_id)
        if job is None:
            self._fail(
                F.make_fault(
                    F.FaultCategory.PROTOCOL,
                    F.PROTOCOL_UNKNOWN_RESOURCE,
                    f"Unknown job: {job_id}",
                    detail={"job_id": job_id},
                )
            )
        return job.model_dump()

    def last_job(self) -> dict:
        job = self.jobs.last
        if job is None:
            self._fail(F.make_fault(F.FaultCategory.PROTOCOL, F.PROTOCOL_UNKNOWN_RESOURCE, "No completed job yet"))
        return job.model_dump()

    def abort_job(self, job_id: str, timeout_s: float = 60.0) -> dict:
        job = self.jobs.get(job_id)
        if job is None:
            self._fail(
                F.make_fault(
                    F.FaultCategory.PROTOCOL,
                    F.PROTOCOL_UNKNOWN_RESOURCE,
                    f"Unknown job: {job_id}",
                    detail={"job_id": job_id},
                )
            )
        # A start holds the command lock. Under it, "this job still runs" and the stop are one step: the job cannot
        # end and the next run begin in between, to be stopped in its place. (A job that ends inside the step leaves
        # a stop request behind with no run; the next start clears it.)
        with self._command_lock:
            job = self.jobs.get(job_id)
            if job.state == JobState.COMPLETED:
                return {"clean": job.outcome == JobOutcome.ABORTED, "timed_out": False, "job": job.model_dump()}
            self._mpc.request_abort_aquisition()  # controller API is misspelled; do not "fix"
        finished = self.jobs.wait(job_id, timeout_s=timeout_s)
        final = self.jobs.get(job_id)
        return {
            "clean": bool(finished and final.outcome == JobOutcome.ABORTED),
            "timed_out": not finished,
            "job": final.model_dump(),
        }

    # -- named method registry (URS API-METH-001..005) --

    def _require_methods(self) -> None:
        if self.methods is None:
            self._fail(
                F.make_fault(
                    F.FaultCategory.CONFIG,
                    F.CONFIG_CAPABILITY_MISSING,
                    "Method registry not attached to the core service",
                )
            )

    def list_methods(self) -> dict:
        self._require_methods()
        return {"methods": self.methods.list()}

    def get_method(self, name: str) -> dict:
        self._require_methods()
        try:
            return self.methods.get(name)
        except F.FaultError as e:
            raise F.FaultError(self._record_fault(e.fault))

    def create_method(self, name: str, config: dict) -> dict:
        self._require_methods()
        try:
            self.methods.save(name, config, overwrite=False)
        except F.FaultError as e:
            raise F.FaultError(self._record_fault(e.fault))
        return {"name": name, "created": True}

    def update_method(self, name: str, config: dict) -> dict:
        self._require_methods()
        try:
            self.methods.save(name, config, overwrite=True)
        except F.FaultError as e:
            raise F.FaultError(self._record_fault(e.fault))
        return {"name": name, "updated": True}

    def delete_method(self, name: str) -> dict:
        self._require_methods()
        if self.jobs.active is not None:
            self._fail(
                F.make_fault(
                    F.FaultCategory.PROTOCOL,
                    F.PROTOCOL_WRONG_STATE,
                    "Cannot delete a method while an acquisition is active",
                    detail={"method": name},
                )
            )
        try:
            self.methods.delete(name)
        except F.FaultError as e:
            raise F.FaultError(self._record_fault(e.fault))
        return {"name": name, "deleted": True}

    def validate_method(self, name: str) -> dict:
        """URS API-METH-004: run the yaml/widget/hardware/channels/regions checks
        (not output_path) against a stored method and return the preflight-style list."""
        self._require_methods()
        try:
            path = str(self.methods.path_for(name))
        except F.FaultError as e:
            raise F.FaultError(self._record_fault(e.fault))
        checks, ctx = self._yaml_checks(AcquisitionRequest(yaml_path=path))
        return self._run_checks_report(checks, ctx, skip_names={"output_path"})

    # ---- debug ---------------------------------------------------------------

    def set_python_exec_enabled(self, enabled: bool) -> None:
        self._python_exec_enabled = enabled
        (self._log.warning if enabled else self._log.info)(f"python_exec {'ENABLED' if enabled else 'disabled'}")

    def python_exec_status(self) -> dict:
        return {"enabled": self._python_exec_enabled}

    def python_exec(self, code: str) -> dict:
        """Execute arbitrary Python with the microscope objects in scope.

        NOT SANDBOXED. Gated by the GUI opt-in toggle; the service refuses when
        disabled. Only expose this endpoint on loopback binds.
        """
        self._refuse_when_shutting_down("debug")
        import tempfile

        import numpy as np

        if not self._python_exec_enabled:
            self._fail(
                F.make_fault(
                    F.FaultCategory.PROTOCOL,
                    F.PROTOCOL_FORBIDDEN,
                    "python_exec is disabled; enable it via Settings in the GUI",
                )
            )
        namespace = {
            "microscope": self._microscope,
            "stage": self._microscope.stage,
            "camera": self._microscope.camera,
            "live_controller": self._microscope.live_controller,
            "objective_store": self._microscope.objective_store,
            "multipoint_controller": self._mpc,
            "scan_coordinates": self._scan_coordinates,
            "gui": self._gui_bridge.gui,
            "np": np,
            "result": None,
            "image": None,
        }
        try:
            exec(code, namespace)  # noqa: S102 - intentionally unsandboxed, opt-in debug tool
        except Exception as e:
            self._fail(
                F.make_fault(
                    F.FaultCategory.INVALID_PARAM,
                    F.INVALID_PARAM_BAD_VALUE,
                    f"python_exec failed: {e}",
                    detail={"exception": type(e).__name__},
                )
            )
        response = {}
        result = namespace.get("result")
        if result is not None:
            try:
                json.dumps(result)
                response["result"] = result
            except (TypeError, ValueError):
                response["result"] = str(result)
        image = namespace.get("image")
        if image is not None and isinstance(image, np.ndarray):
            path = os.path.join(tempfile.gettempdir(), "squid_python_exec_image.tiff")
            try:
                try:
                    import tifffile

                    tifffile.imwrite(path, image)
                except ImportError:
                    path = path.replace(".tiff", ".npy")
                    np.save(path, image)
            except Exception as e:
                self._fail(
                    F.make_fault(
                        F.FaultCategory.IO,
                        F.IO_GENERIC,
                        f"python_exec image save failed: {e}",
                        detail={"exception": type(e).__name__},
                    )
                )
            response["image_path"] = path
            response["image_shape"] = list(image.shape)
            response["image_dtype"] = str(image.dtype)
        return response

    def debug_settings(self) -> dict:
        """URS API-COMPAT-002 delta: REST parity for the legacy TCP view/performance
        debug commands (_cmd_get_view_settings / _cmd_get_performance_mode).
        `performance_mode` is None when no GUI is attached (headless service).

        Note: the legacy `display_plate_view` field is intentionally not
        reproduced here -- `control._def.DISPLAY_PLATE_VIEW` no longer exists in
        this codebase; plate view was unified into the mosaic view
        (UnifiedMosaicWidget), governed solely by `display_mosaic_view`.
        """
        import control._def

        return {
            "performance_mode": self._gui_bridge.get_performance_mode(),
            "save_downsampled_well_images": control._def.SAVE_DOWNSAMPLED_WELL_IMAGES,
            "save_downsampled_overview": control._def.SAVE_DOWNSAMPLED_OVERVIEW,
            "display_mosaic_view": control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY,
        }

    def set_debug_settings(self, req: DebugSettingsRequest) -> dict:
        """URS API-COMPAT-002 delta: REST parity for the legacy TCP
        _cmd_set_view_settings / _cmd_set_performance_mode commands. View settings
        are applied directly to `control._def` (module import, so MCP-driven
        reloads and other readers see the change immediately); `performance_mode`
        is switched on the window's thread and waited for (see GuiBridge.set_performance_mode),
        so the returned snapshot shows it.
        """
        import control._def

        if req.performance_mode is not None:
            if not self._gui_bridge.has_gui:
                self._fail(
                    F.make_fault(
                        F.FaultCategory.CONFIG,
                        F.CONFIG_CAPABILITY_MISSING,
                        "No GUI attached; cannot set performance_mode",
                        component="debug",
                    )
                )
            self._gui_bridge.set_performance_mode(req.performance_mode)

        if req.save_downsampled_well_images is not None:
            control._def.SAVE_DOWNSAMPLED_WELL_IMAGES = req.save_downsampled_well_images

        if req.save_downsampled_overview is not None:
            control._def.SAVE_DOWNSAMPLED_OVERVIEW = req.save_downsampled_overview

        if req.display_mosaic_view is not None:
            control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY = req.display_mosaic_view

        return self.debug_settings()
