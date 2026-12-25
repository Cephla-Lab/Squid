"""One button for a plate: find the focus, then run a saved method on the wells.

PlateScan drives SquidCoreService as a client would, on a thread of its own, so a scan goes on when the page that
started it is closed. The focus is automatic unless a person has checked and set it.
"""

import dataclasses
import math
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, List, Optional, Tuple

import control._def
import squid.logging
from squid_service import faults as F
from squid_service.focus_search import FocusSearch, depth_of_field_um, search_focus
from squid_service.jobs import JobOutcome
from squid_service.live_picture import LivePicture, sharpness, to_jpeg
from squid_service.models import (
    AcquisitionOverrides,
    AcquisitionRequest,
    AutofocusOverride,
    MoveRequest,
    PlateScanRequest,
    ZMillimeters,
)
from squid_service.wells import parse_well_names, well_center_mm

# The search goes this far up and down from where Z is. Up is toward the sample: an immersion objective has little
# room to it, so it gets less.
SEARCH_UM = 100.0
SEARCH_IMMERSION_UM = 50.0
IMMERSION_NA = 1.0
# Laser autofocus holds a distance to the plate's bottom, and another kind of plate has its sample at another one. So
# the height it gives is checked on images this far up and down, and given up where the image there is this much less
# sharp than the best.
LASER_CHECK_UM = 30.0
LASER_CHECK_LEAST = 0.5
WELLS_TRIED = 3  # an empty well has nothing to focus on
LONGEST_STEP_UM = 50.0
LIVE_WITHOUT_VIEWER_S = 10.0  # the light goes off when no page has asked for a picture for this long
_PLATE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,79}$")


class Phase(str, Enum):
    IDLE = "IDLE"
    FOCUSING = "FOCUSING"
    FOCUS_READY = "FOCUS_READY"  # found by "Check focus": nothing runs, the person looks at it
    FOCUS_FAILED = "FOCUS_FAILED"  # nothing was scanned: a person has to set the focus
    SCANNING = "SCANNING"
    DONE = "DONE"
    STOPPED = "STOPPED"
    FAILED = "FAILED"


BUSY = (Phase.FOCUSING, Phase.SCANNING)


class _Stopped(Exception):
    pass


class _NoFocus(Exception):
    pass


@dataclass
class Focus:
    z_mm: float
    how: str  # "laser", "images" or "person"
    well: Optional[str]
    objective: str
    laser_reference: bool  # laser autofocus holds this height during the scan
    curve: List[Tuple[float, float]] = field(default_factory=list)


@dataclass
class _Plan:
    """What the focus search needs of a request."""

    places: List[Tuple[str, float, float]]
    channel: str


class PlateScan:
    def __init__(self, service):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._service = service
        self._microscope = service._microscope
        self.picture = LivePicture(self._microscope.camera)
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._phase, self._message = Phase.IDLE, ""
        self._focus: Optional[Focus] = None
        self._job_id: Optional[str] = None
        self._plate_name: Optional[str] = None
        self._live = False
        self._last_viewed = 0.0

    # ---- what the page shows ----

    def status(self) -> dict:
        job = self._service.jobs.get(self._job_id) if self._job_id else None
        active = self._service.jobs.active
        with self._lock:
            return {
                "phase": self._phase.value,
                "message": self._message,
                "plate_name": self._plate_name,
                "focus": dataclasses.asdict(self._focus) if self._focus else None,
                "live": self._live and self._microscope.live_controller.is_live,
                "job": job.model_dump() if job else None,
                "other_run": active is not None and active.job_id != self._job_id,  # started elsewhere
                "instrument_state": self._service.state.value,
                "z_mm": self._microscope.stage.get_pos().z_mm,
                "objective": self._microscope.objective_store.current_objective,
            }

    def frame(self, after: int, timeout_s: float = 2.0) -> Optional[Tuple[int, bytes, float]]:
        """(number, JPEG, sharpness) of the newest frame that is not the one of number `after`; None: no new one."""
        self._last_viewed = time.monotonic()
        newest = self.picture.newer_than(after, timeout_s)
        if newest is None:
            return None
        number, image = newest
        return number, to_jpeg(image), sharpness(image)

    # ---- commands ----

    def start(self, req: PlateScanRequest) -> dict:
        if not _PLATE_NAME.match(req.plate_name):
            self._refuse(
                "The plate name can have letters, digits, spaces and _ . - and must start with a letter or digit"
            )
        run = AcquisitionRequest(
            method=req.method,
            experiment_id=req.plate_name,
            operator=req.operator,
            overrides=AcquisitionOverrides(wells=req.wells, output_path=req.output_path),
        )
        plan = self._check(run)
        self._begin(lambda: self._scan(run, plan, req.focus == "automatic"), "Finding the focus", req.plate_name)
        return self.status()

    def check_focus(self, method: str, wells: Optional[str]) -> dict:
        """Find the focus as a scan would, and stay there for a person to look at it."""
        plan = self._check(AcquisitionRequest(method=method, overrides=AcquisitionOverrides(wells=wells)))
        self._begin(lambda: self._only_focus(plan), "Finding the focus", None)
        return self.status()

    def stop(self) -> dict:
        self._stop.set()
        with self._lock:
            job_id = self._job_id if self._phase == Phase.SCANNING else None
        if job_id is not None:
            self._service.abort_job(job_id, timeout_s=0.0)
        return self.status()

    def step(self, um: float) -> dict:
        """Move Z a little, to adjust the focus by eye."""
        self._refuse_while_busy()
        self._service.move(MoveRequest(mode="relative", z=um / 1000.0))
        return self.status()

    def use_this_focus(self) -> dict:
        """Take the height of now for the next scan, instead of finding it."""
        self._refuse_while_busy()
        with self._not_live():
            with self._service._exclusive("autofocus"), self._service._holding_stage("autofocus"):
                self._piezo_to_stage()
                reference = self._store_laser_reference()
            focus = self._focus_here("person", None, reference)
        with self._lock:
            self._focus, self._phase = focus, Phase.FOCUS_READY
            self._message = "Your focus is used for the next scan"
        return self.status()

    def forget_focus(self) -> dict:
        self._refuse_while_busy()
        with self._lock:
            self._focus, self._phase, self._message = None, Phase.IDLE, ""
        return self.status()

    def live(self, on: bool, channel: Optional[str]) -> dict:
        """The live picture. It goes off by itself when no page looks at it, so that the light does not stay on."""
        if on:
            self._refuse_while_busy()
            if channel is not None:
                self._service.select_channel(channel)
            self._last_viewed = time.monotonic()
            if not self._microscope.live_controller.is_live:
                self._service.live(True)
                self._live = True
                threading.Thread(target=self._live_watch, daemon=True, name="LivePictureWatch").start()
        elif self._microscope.live_controller.is_live:
            self._service.live(False)
            self._live = False
        return self.status()

    def close(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=30.0)
        self.picture.close()

    # ---- the thread ----

    def _begin(self, work: Callable[[], None], message: str, plate_name: Optional[str]) -> None:
        with self._lock:
            phase = self._phase
            if phase not in BUSY:
                self._phase, self._message = Phase.FOCUSING, message
                self._plate_name, self._job_id = plate_name, None
                self._stop.clear()
                self._thread = threading.Thread(target=self._run, args=(work,), daemon=True, name="PlateScan")
        if phase in BUSY:  # two clicks at once
            self._refuse_as_busy(phase)
        self._thread.start()

    def _run(self, work: Callable[[], None]) -> None:
        try:
            work()
        except _Stopped:
            self._end(Phase.STOPPED, "Stopped before the scan started")
        except _NoFocus as e:
            self._end(Phase.FOCUS_FAILED, str(e))
        except F.FaultError as e:
            self._end(Phase.FAILED, e.fault.message)
        except Exception:
            self._log.exception("plate scan failed")
            self._end(Phase.FAILED, "Something went wrong: the log says what")

    def _end(self, phase: Phase, message: str) -> None:
        with self._lock:
            self._phase, self._message = phase, message

    def _only_focus(self, plan: _Plan) -> None:
        with self._not_live():
            focus = self._find_focus(plan)
        with self._lock:
            self._focus, self._phase = focus, Phase.FOCUS_READY
            self._message = "Focus found. Adjust it if you need to"

    def _scan(self, run: AcquisitionRequest, plan: _Plan, automatic: bool) -> None:
        with self._not_live(resume=False):  # else the acquisition turns the live light on again when it ends
            if automatic:
                focus = self._focus
                objective = self._microscope.objective_store.current_objective
                if focus is None or focus.how != "person" or focus.objective != objective:
                    focus = self._find_focus(plan)
                    with self._lock:
                        self._focus = focus
                run.z_reference = ZMillimeters(z_mm=focus.z_mm)
                # Held during the scan by laser autofocus where there is one, else by autofocus on the images. Not by
                # the images after a person's choice: they would put it back.
                if focus.laser_reference:
                    run.autofocus = AutofocusOverride(reflection=True)
                elif focus.how == "images":
                    run.autofocus = AutofocusOverride(reflection=False, contrast=True)
                else:
                    run.autofocus = AutofocusOverride(reflection=False)
            self._stop_here()
            handle = self._service.start_acquisition(run)
        job_id = handle["job_id"]
        with self._lock:
            self._job_id, self._phase, self._message = job_id, Phase.SCANNING, "Scanning"
        if self._stop.is_set():  # pressed while the acquisition was starting
            self._service.abort_job(job_id, timeout_s=0.0)
        while not self._service.jobs.wait(job_id, timeout_s=5.0):
            pass
        job = self._service.jobs.get(job_id)
        with self._lock:
            self._focus = None  # of this plate: the next one is focused anew
        if job.outcome == JobOutcome.SUCCESS and not job.progress.af_failures:
            self._end(Phase.DONE, "The scan is complete")
        elif job.outcome == JobOutcome.SUCCESS:
            self._end(Phase.DONE, f"The scan is complete, but autofocus failed {job.progress.af_failures} times")
        elif job.outcome == JobOutcome.PARTIAL:
            self._end(Phase.DONE, "The scan ended with errors: some images may be missing")
        elif job.outcome == JobOutcome.ABORTED:
            self._end(Phase.STOPPED, "The scan was stopped")
        else:
            self._end(Phase.FAILED, job.fault.message if job.fault else "The scan failed")

    # ---- the focus ----

    def _find_focus(self, plan: _Plan) -> Focus:
        """Go to a well and bring it into focus. Where nothing is found, Z is back where it was."""
        service, stage = self._service, self._microscope.stage
        with service._exclusive("autofocus"), service._holding_stage("autofocus"):
            self._piezo_home()
            start_z_mm = stage.get_pos().z_mm
            reasons, stopped = [], False
            try:
                for well, x, y in plan.places:
                    self._stop_here()
                    self._say(f"Finding the focus in {well}")
                    self._microscope.move_x_to(x)
                    self._microscope.move_y_to(y)
                    if self._laser_focus():
                        at_laser_mm = stage.get_pos().z_mm
                        found = self._image_focus(plan.channel, at_laser_mm, LASER_CHECK_UM)
                        best = max(sharp for _, sharp in found.curve)
                        # No sharpest height: an empty well, say, where the laser is all there is to go by
                        if found.z_um is None or self._sharpness_at(at_laser_mm) >= LASER_CHECK_LEAST * best:
                            self._microscope.move_z_to(at_laser_mm)
                            return self._focus_here("laser", well, True, found.curve)
                        self._log.warning(
                            f"The stored laser autofocus reference is {found.z_um - at_laser_mm * 1000:.1f} um from "
                            f"the sharpest image in {well}: a new reference is set there"
                        )
                    else:
                        found = self._image_focus(plan.channel, start_z_mm)
                    if found.z_um is not None:
                        self._microscope.move_z_to(found.z_um / 1000.0)
                        return self._focus_here("images", well, self._store_laser_reference(), found.curve)
                    reasons.append(f"{well}: {found.reason}")
                    self._microscope.move_z_to(start_z_mm)
            except _Stopped:
                # Raised between moves. It goes on outside: an error here would mean a move that failed, with the
                # stage perhaps still moving.
                stopped = True
                self._microscope.move_z_to(start_z_mm)
            except BaseException:
                self._microscope.move_z_to(start_z_mm)
                raise
        if stopped:
            raise _Stopped()
        raise _NoFocus("No focus found, so nothing was scanned. " + ". ".join(reasons) + ".")

    def _laser_focus(self) -> bool:
        """By the stored laser reference of this objective, if there is one and the spot is in its range."""
        controller = self._laser()
        if controller is None or not controller.is_initialized or not controller.laser_af_properties.has_reference:
            return False
        if not controller.move_to_target(0.0):
            return False
        self._piezo_to_stage()
        return True

    def _sharpness_at(self, z_mm: float) -> float:
        self._stop_here()
        self._microscope.move_z_to(z_mm)
        with self._streaming():
            return sharpness(self._microscope.acquire_image())

    @contextmanager
    def _streaming(self):
        camera = self._microscope.camera
        if camera.get_is_streaming():
            yield
            return
        camera.start_streaming()
        try:
            yield
        finally:
            camera.stop_streaming()

    def _image_focus(self, channel: str, around_z_mm: float, most_um: float = math.inf) -> FocusSearch:
        scope = self._microscope
        store = scope.objective_store
        na = float(store.objectives_dict[store.current_objective].get("NA") or 0.3)
        reach = min(most_um, SEARCH_IMMERSION_UM if na >= IMMERSION_NA else SEARCH_UM)
        axis = scope.stage.get_config().Z_AXIS
        low = max(around_z_mm * 1000 - reach, axis.MIN_POSITION * 1000)
        high = min(around_z_mm * 1000 + reach, axis.MAX_POSITION * 1000)
        pixel_um = store.get_pixel_size_factor() * scope.camera.get_pixel_size_binned_um()
        config = scope.live_controller.get_channel_by_name(store.current_objective, channel)
        scope.live_controller.set_microscope_mode(config)

        with self._streaming():
            return search_focus(
                lambda z_um: self._sharpness_at(z_um / 1000.0), low, high, depth_of_field_um(na, pixel_um)
            )

    def _laser(self):
        return self._microscope.laser_autofocus_controller if self._microscope.addons.camera_focus else None

    def _store_laser_reference(self) -> bool:
        """Make this height the one laser autofocus holds. False where there is no laser autofocus, or it finds no
        spot: the scan then does without."""
        controller = self._laser()
        if controller is None:
            return False
        try:
            if not controller.is_initialized and not controller.initialize_auto():
                return False
            return bool(controller.set_reference())
        except Exception:
            self._log.exception("laser autofocus could not be set up at the focus that was found")
            return False

    def _focus_here(self, how: str, well: Optional[str], laser_reference: bool, curve=()) -> Focus:
        return Focus(
            z_mm=self._microscope.stage.get_pos().z_mm,
            how=how,
            well=well,
            objective=self._microscope.objective_store.current_objective,
            laser_reference=laser_reference,
            curve=[(z / 1000.0, s) for z, s in curve],
        )

    def _piezo_home(self) -> None:
        piezo = self._microscope.addons.piezo_stage
        if piezo is not None:
            piezo.home()
            time.sleep(control._def.MULTIPOINT_PIEZO_DELAY_MS / 1000)

    def _piezo_to_stage(self) -> None:
        """Laser autofocus moves the piezo where there is one, and a scan starts with it at home: the stage takes
        over what the piezo moved."""
        piezo = self._microscope.addons.piezo_stage
        if piezo is None:
            return
        before = piezo.position
        self._piezo_home()
        self._microscope.move_z_to(self._microscope.stage.get_pos().z_mm + (before - piezo.position) / 1000.0)

    # ---- helpers ----

    def _check(self, run: AcquisitionRequest) -> _Plan:
        """Refuse at once what would only fail after the focus, and say where and with what to focus."""
        self._refuse_while_busy()
        report = self._service.preflight(run)
        if not report["ok"]:
            self._refuse(next(c["message"] for c in report["checks"] if not c["ok"]))
        data, raw = self._service._load_yaml_or_fault(self._service._resolve_yaml_path(run))
        wells = run.overrides.wells or data.wells
        if wells:
            plate = raw.get("sample", {}).get("wellplate_format", "96 well plate")
            places = [(name, *well_center_mm(name, plate)) for name in parse_well_names(wells)]
        else:
            places = [
                (region.get("name", "region"), *region["center_mm"][:2])
                for region in data.wellplate_regions
                if region.get("center_mm")
            ]
        if not places:
            self._refuse("The method has no wells to focus in")
        middle = len(places) // 2
        places = list(dict.fromkeys([places[0], places[middle], places[-1]]))[:WELLS_TRIED]
        # Fluorescence is sharpest in focus; a transmitted-light image of cells can have least contrast there.
        channel = next((c for c in data.channel_names if "fluorescence" in c.lower()), data.channel_names[0])
        return _Plan(places, channel)

    def _say(self, message: str) -> None:
        with self._lock:
            self._message = message

    def _stop_here(self) -> None:
        if self._stop.is_set():
            raise _Stopped()

    def _refuse(self, message: str):
        self._service._fail(F.make_fault(F.FaultCategory.INVALID_PARAM, F.INVALID_PARAM_BAD_VALUE, message))

    def _refuse_while_busy(self) -> None:
        with self._lock:
            phase = self._phase
        if phase in BUSY:
            self._refuse_as_busy(phase)

    def _refuse_as_busy(self, phase: Phase):
        doing = "finding the focus" if phase == Phase.FOCUSING else "scanning"
        self._service._fail(
            F.make_fault(F.FaultCategory.PROTOCOL, F.PROTOCOL_WRONG_STATE, f"The microscope is {doing}")
        )

    def _not_live(self, resume: bool = True):
        return _LiveOff(self, resume)

    def _live_watch(self) -> None:
        while self._live:
            time.sleep(1.0)
            if self._live and time.monotonic() - self._last_viewed > LIVE_WITHOUT_VIEWER_S:
                try:
                    self.live(False, None)
                    self._log.info("No page looks at the live picture any more: it is off")
                except F.FaultError:
                    pass  # another command is running: asked again in a second


class _LiveOff:
    """Live is off inside, and on again after where it was on."""

    def __init__(self, scan: PlateScan, resume: bool):
        self._scan, self._resume, self._was_live = scan, resume, False

    def __enter__(self):
        if self._scan._microscope.live_controller.is_live:
            self._was_live = True
            self._scan._service.live(False)

    def __exit__(self, *exc):
        if self._was_live and self._resume:
            self._scan._service.live(True)
        else:
            self._scan._live = False
