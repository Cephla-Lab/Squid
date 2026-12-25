"""What ties the web workflows to the running Squid: its window, its acquisition controller, its Qt thread.

The web server's threads must not touch widgets, so everything that reads or presses them goes through GuiCalls,
which runs it on the thread of Squid's window and waits for the answer. An acquisition is started the way the
workflow runner starts one: through the acquisition tab, so the window shows it running and every check of the
Start button applies.
"""

import os
import threading
import time
from typing import Callable, Dict, Optional

from qtpy.QtCore import QObject, Qt, QThread, Signal

import squid.logging
from control.core.sample_plane_search import SamplePlaneSearchParams
from control.web.server import WebServer, WorkflowError
from control.web.workflows.gel import GelWorkflow, stack_for_page


class GuiCalls(QObject):
    """Runs a function on the thread this object lives on (create it on the window's thread) and waits for it."""

    _call = Signal(object)
    _later = Signal(object)

    def __init__(self):
        super().__init__()
        self._closed = False
        self._call.connect(self._run, Qt.QueuedConnection)
        self._later.connect(lambda function: None if self._closed else function(), Qt.QueuedConnection)

    def close(self) -> None:
        """Squid is closing: what is still waiting for the window's thread is refused, not run. A call a page
        sent just before must not press a button of a window whose microscope is being let go."""
        self._closed = True

    def later(self, function: Callable) -> None:
        """Run function() on this object's thread soon, without waiting for it."""
        self._later.emit(function)

    def _run(self, job) -> None:
        function, done, out, claim = job
        if not claim.acquire(blocking=False):
            return  # the caller gave up waiting: what it asked for must not happen later, unannounced
        try:
            if self._closed:
                raise WorkflowError("Squid is closing.", 503)
            out["value"] = function()
        except BaseException as e:  # handed to the caller, on its own thread
            out["error"] = e
        finally:
            done.set()

    def run(self, function: Callable, timeout_s: float = 30.0):
        """function()'s result. Raises WorkflowError when the window's thread does not get to it in timeout_s
        (a dialog is open, say); the function is then never run. Once it has begun, it is waited for."""
        if self._closed:
            raise WorkflowError("Squid is closing.", 503)
        if QThread.currentThread() is self.thread():
            return function()
        # Whoever takes the claim first decides: the window's thread runs the function, or the caller withdraws it.
        done, out, claim = threading.Event(), {}, threading.Lock()
        self._call.emit((function, done, out, claim))
        if not done.wait(timeout_s):
            if claim.acquire(blocking=False):
                raise WorkflowError(
                    "Squid's window did not answer: a dialog may be waiting on the microscope computer.", 503
                )
            done.wait()  # it began just before the time was up
        if "error" in out:
            raise out["error"]
        return out["value"]


class SquidGelHost:
    """The host of the Cells on gel workflow (see control.web.workflows.gel) on a running Squid."""

    def __init__(self, gui, controller, scan_coordinates, objective_store, gui_calls: GuiCalls):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._gui = gui
        self._controller = controller
        self._scan_coordinates = scan_coordinates
        self._objective_store = objective_store
        self._calls = gui_calls
        self._last_setup: Optional[dict] = None
        # The tab whose search this page turned on for the run it started: off again when the run ends, so that
        # Start Acquisition in Squid stays an acquisition without the search.
        self._search_on_in = None
        # Held while this page moves the microscope outside an acquisition (a look at a FOV); taken for good
        # when Squid closes (close()), after which nothing more is begun.
        self._microscope_in_use = threading.Lock()
        self._closing = False
        finished = getattr(controller, "acquisition_finished", None)
        if hasattr(finished, "connect"):
            finished.connect(lambda: self._calls.later(self._search_off))

    # ------------------------------------------------------------------ on any thread

    def in_progress(self) -> bool:
        return bool(self._controller.acquisition_in_progress())

    def progress(self) -> Optional[Dict[str, int]]:
        return self._controller.acquisition_progress()

    def abort(self) -> None:
        self._controller.request_abort_aquisition()

    def folder(self) -> Optional[str]:
        base_path, experiment = self._controller.base_path, self._controller.experiment_ID
        return os.path.join(base_path, experiment) if base_path and experiment else None

    def plan(self) -> dict:
        return {k: list(v) for k, v in dict(self._scan_coordinates.region_fov_coordinates).items()}

    def plate(self) -> Optional[dict]:
        """The well plate on the stage, every well of it; None for a glass slide."""
        import control._def
        from control.core.plate_transform import plate_transform_for
        from control.core.scan_coordinates import ScanCoordinates

        name = self._scan_coordinates.format
        if name in (None, "glass slide", "0"):
            return None
        try:
            settings = control._def.get_wellplate_settings(name)
            transform = plate_transform_for(name)
            rows, cols = int(settings["rows"]), int(settings["cols"])
            wells = {
                f"{ScanCoordinates._index_to_row(row)}{col + 1}": [float(v) for v in transform.well_center_mm(row, col)]
                for row in range(rows)
                for col in range(cols)
            }
            return {
                "format": str(name),
                "rows": rows,
                "cols": cols,
                "well_size_mm": float(settings["well_size_mm"]),
                "shape": str(settings.get("well_shape", "circle")),
                "wells": wells,
            }
        except Exception as e:  # the map is drawn without the plate
            self._log.debug(f"no plate for the map: {e}")
            return None

    def fov_mm(self) -> Optional[float]:
        try:
            return float(
                self._objective_store.get_pixel_size_factor() * self._scan_coordinates.camera.get_fov_size_mm()
            )
        except Exception:
            return None

    def setup(self) -> dict:
        """What is set up in the window. While the window is busy (a dialog is open), what it last said: the
        page of a running acquisition keeps its map and its issues up to date."""
        try:
            self._last_setup = self._calls.run(self._setup, timeout_s=2.0)
        except WorkflowError:
            if self._last_setup is None:
                raise
            busy = "Squid's window is busy: a dialog may be waiting on the microscope computer."
            return {**self._last_setup, "notes": [*self._last_setup["notes"], busy]}
        return self._last_setup

    def start(
        self, params: SamplePlaneSearchParams, survey_only: bool, map_path: Optional[str], tab: Optional[str] = None
    ) -> None:
        """Start the acquisition of the tab on show. tab: the tab the page read its setup from (setup()["tab"]);
        when Squid shows another one by now, nothing is started. Whether the tab is still handed over to the page
        and can start is checked in the same step on the window's thread, not before it."""
        self._calls.run(lambda: self._start(params, survey_only, map_path, tab), timeout_s=60.0)

    def close(self, timeout_s: float = 15.0) -> bool:
        """Squid is closing: the pages begin nothing more, and a look at a FOV that is under way is waited for
        (it puts z back where it took it from), so that the microscope is let go only after it. False when the
        look was still going after timeout_s. Called on the window's thread, before anything is closed."""
        self._closing = True
        self._calls.close()
        return self._microscope_in_use.acquire(timeout=timeout_s)  # kept: nothing comes after it

    def look(self, x_mm: float, y_mm: float, height_um: float, channel: str):
        """One frame of the place (x, y), in a channel, height_um above the plane laser AF puts z on there (above
        where z is, without laser AF). The stage is held for it, as for any other move: refused while an
        acquisition, a homing or another move has it. z is back on the reference plane afterwards.

        On the caller's thread, not the window's: it takes seconds, and Squid's window stays free."""
        if not self._microscope_in_use.acquire(blocking=False):
            raise WorkflowError("Squid is closing." if self._closing else "Another FOV is being looked at.", 409)
        try:
            if self._closing:
                raise WorkflowError("Squid is closing.", 503)
            return self._look(x_mm, y_mm, height_um, channel)
        finally:
            self._microscope_in_use.release()

    def _look(self, x_mm: float, y_mm: float, height_um: float, channel: str):
        import squid.stage.utils
        from squid.stage.reservation import StageMotionRefused

        microscope = self._controller.microscope
        live = microscope.live_controller
        if self.in_progress():
            raise WorkflowError("An acquisition is running.", 409)
        if live.is_live:
            raise WorkflowError("Stop the live view in Squid first: no picture of a FOV is taken while it runs.", 409)
        config = live.get_channel_by_name(self._objective_store.current_objective, channel)
        if config is None:
            raise WorkflowError(f"'{channel}' is not a channel of this objective.")
        try:
            hold = microscope.stage_motion.take("the Cells on gel page is looking at a FOV")
        except StageMotionRefused as e:
            raise WorkflowError(f"The stage is in use: {e.reason}.", 409)
        try:
            microscope.move_x_to(x_mm)
            microscope.move_y_to(y_mm)
            laser_af = getattr(self._controller, "laserAutoFocusController", None)
            if (self._last_setup or {}).get("laser_af") and laser_af is not None and not laser_af.move_to_target(0):
                raise WorkflowError("Laser AF did not find the coverslip at this FOV.")
            reference_z_mm = microscope.stage.get_pos().z_mm
            try:
                microscope.move_z_to(reference_z_mm + height_um / 1000)
                time.sleep(squid.stage.utils.z_stabilization_time_s())
                live.set_microscope_mode(config)
                return microscope.acquire_image()
            finally:
                microscope.move_z_to(reference_z_mm)  # where laser AF reaches from, at the next FOV
        except WorkflowError:
            raise
        except Exception as e:
            self._log.exception("Could not take the picture of a FOV")
            raise WorkflowError(f"The picture could not be taken: {e}", 500)
        finally:
            hold.release()

    def set_search(self, params: SamplePlaneSearchParams) -> None:
        """Settings changed on the page: they are the tab's too, and are remembered where the tab's are."""

        def change():
            tab = self._tab()
            if tab is not None:
                tab.set_sample_plane_search_settings(params)

        self._calls.run(change)

    # ------------------------------------------------------------------ on the window's thread

    def _tab(self):
        """The acquisition tab on show, if it is one that can run this workflow."""
        tab = self._gui.recordTabWidget.currentWidget()
        if hasattr(tab, "toggle_acquisition") and hasattr(tab, "set_sample_plane_search_on"):
            return tab
        return None

    def _setup(self) -> dict:
        running = self.in_progress()
        info = {
            "objective": self._objective_store.current_objective,
            "tab": None,
            "channels": [],
            "laser_af": False,
            "nz": 1,
            "dz_um": None,
            "nt": 1,
            "save_to": None,
            "problems": [],
            "notes": [],
        }
        problems, notes = info["problems"], info["notes"]
        tab = self._tab()
        if tab is None:
            problems.append(
                "Open the Wellplate Multipoint or the Flexible Multipoint tab in Squid: the acquisition is set "
                "up there (wells or regions, channels, z-stack, where to save)."
            )
            return info
        info["tab"] = (
            "Wellplate Multipoint" if getattr(tab, "combobox_xy_mode", None) is not None else "Flexible Multipoint"
        )
        info["search"] = tab._sample_plane_search_params.as_dict()  # the page shows the tab's settings
        info["channels"] = list(tab.channel_sequence.ordered_selected_names())
        info["channels_available"] = tab.sample_plane_search_channels()  # to find the cells in
        laser_af_box = getattr(tab, "checkbox_withReflectionAutofocus", None)
        info["laser_af"] = bool(laser_af_box is not None and laser_af_box.isChecked())
        info["nz"], info["dz_um"], info["nt"] = tab.entry_NZ.value(), tab.entry_deltaZ.value(), tab.entry_Nt.value()
        info["save_to"] = tab.lineEdit_savingDir.text() if tab.base_path_is_set else None
        z_mode = getattr(tab, "combobox_z_mode", None)  # the wellplate tab's; the flexible tab has combobox_z_stack
        config = "FROM CENTER" if z_mode is not None and z_mode.currentText() == "From Center" else "FROM BOTTOM"
        if z_mode is None:
            config = str(tab.combobox_z_stack.currentData())
        info["stack"] = stack_for_page(int(info["nz"]), float(info["dz_um"]), config)
        piezo_box = getattr(tab, "checkbox_usePiezo", None)
        info["piezo"] = bool(piezo_box is not None and piezo_box.isChecked())
        info["handed_over"] = bool(tab.workflow_in_use())

        # The handoff first: until the tab's acquisition is the page's to start, nothing else matters.
        if not info["handed_over"] and not running:
            problems.append(
                f"Turn on Use Workflow in Squid's {info['tab']} tab: it hands the start of this acquisition "
                "over to this page."
            )

        if getattr(self._controller.microscope, "stage_homing_in_progress", False):
            problems.append("The stage is homing: wait for it to finish.")
        if not info["channels"]:
            problems.append(
                "Select the channels to image in Squid's acquisition tab. The cells are found in the first one, "
                "unless another is chosen here."
            )
        search_channel = info["search"].get("channel")
        if search_channel and search_channel not in info["channels_available"]:
            problems.append(
                f"The cells are set to be found in '{search_channel}', which is not a channel of the "
                f"{info['objective']} objective: choose another under Survey the sample."
            )
        if not tab.base_path_is_set:
            problems.append("Choose the folder to save to in Squid's acquisition tab.")
        if not any(len(v) for v in self._scan_coordinates.region_fov_coordinates.values()):
            problems.append("Select the wells or regions to image in Squid's acquisition tab.")
        set_range = z_mode is not None and tab.checkbox_z.isChecked() and z_mode.currentText() == "Set Range"
        if set_range:
            problems.append(
                "The Z mode in Squid's acquisition tab is Set Range, which holds every FOV at the same z. "
                "Choose From Center."
            )
        # What this workflow needs of the acquisition: laser AF, and a z-stack centred on the cells.
        if info["laser_af"]:
            laser_af = getattr(self._controller, "laserAutoFocusController", None)
            if laser_af is not None and not laser_af.laser_af_properties.has_reference:
                problems.append(
                    "Laser AF is on but has no reference: set it in Squid's Laser AF tab, with the top of the "
                    "coverslip in focus."
                )
        elif getattr(self._controller.microscope, "_simulated", False):
            notes.append(
                "Simulation: laser AF has nothing to lock on, so it is left off and every FOV starts from where "
                "z is. On a microscope this workflow needs Laser AF on."
            )
        elif laser_af_box is None or not laser_af_box.isEnabled():
            problems.append(
                "This workflow needs laser AF, to start every FOV from the coverslip, and Laser AF cannot be "
                "turned on in Squid's acquisition tab as it is set up now."
            )
        else:
            problems.append(
                "Turn Laser AF on in Squid's acquisition tab (its reference set with the top of the coverslip "
                "in focus): this workflow starts every FOV from the coverslip."
            )
        if not set_range and info["stack"]["nz"] > 1 and info["stack"]["from"] != "center":
            problems.append(
                "Choose From Center for the z-stack in Squid's acquisition tab: this workflow centres the stack "
                "on the plane where the cells are sharpest."
            )
        return info

    def _search_off(self) -> None:
        tab, self._search_on_in = self._search_on_in, None
        if tab is not None and not self.in_progress():
            tab.set_sample_plane_search_on(None)

    def _start(
        self, params: SamplePlaneSearchParams, survey_only: bool, map_path: Optional[str], expected_tab: Optional[str]
    ) -> None:
        tab = self._tab()
        if tab is None:
            raise WorkflowError("Open the Wellplate Multipoint or the Flexible Multipoint tab in Squid.")
        if self.in_progress():
            raise WorkflowError("An acquisition is running.", 409)
        # The page checked the setup in an earlier call, and the window has gone on since: the tab on show, its
        # Use Workflow switch and what it is set up to image are checked again here, in the step that starts.
        setup = self._setup()
        if expected_tab and setup["tab"] != expected_tab:
            raise WorkflowError(
                f"Squid now shows its {setup['tab']} tab, and this page was set up from the {expected_tab} tab: "
                "nothing was started. Check the setup here, then start again.",
                409,
            )
        if setup["problems"]:
            raise WorkflowError(setup["problems"][0], 409)
        tab.set_sample_plane_search_on(params)
        self._search_on_in = tab
        problem = tab.configure_controller_from_ui()
        self._controller.set_sample_plane_run(survey_only=survey_only, map_path=map_path)
        problem = problem or self._controller.sample_plane_search_problem()
        if problem:
            self._controller.set_sample_plane_run()
            self._search_off()
            raise WorkflowError(problem)
        tab.btn_startAcquisition.setChecked(True)
        tab.toggle_acquisition(True, ask_about_restart=False)
        if not self.in_progress():
            self._controller.set_sample_plane_run()
            self._search_off()
            refusal = getattr(self._controller, "last_start_refusal", None)
            raise WorkflowError(
                f"Squid did not start the acquisition: {refusal}"
                if refusal
                else "Squid did not start the acquisition. Its window or its log says why."
            )


def build_web_server(gui, microscope, host: str, port: int) -> WebServer:
    """The web server of a running Squid, with every workflow it offers. Call it on the window's thread."""
    calls = GuiCalls()
    gel_host = SquidGelHost(gui, gui.multipointController, gui.scanCoordinates, microscope.objective_store, calls)
    server = WebServer([GelWorkflow(gel_host)], host=host, port=port)
    server.on_close(calls.close)

    def close_gel():
        if not gel_host.close():
            squid.logging.get_logger("web workflows").warning("A look at a FOV was still going when Squid closed")

    server.on_close(close_gel)
    server._gui_calls = calls  # keeps the QObject alive as long as the server
    return server


def install_web_workflows(app, win, microscope, menu_bar, start: bool = False) -> WebServer:
    """Give a running Squid its web workflows: the server (started now, or from the menu) and the Settings
    menu items that turn it on and open its page."""
    import webbrowser

    from qtpy.QtWidgets import QAction, QMessageBox

    import control._def

    log = squid.logging.get_logger("web workflows")
    server = build_web_server(win, microscope, control._def.WEB_SERVER_HOST, int(control._def.WEB_SERVER_PORT))
    win.web_server = server
    app.aboutToQuit.connect(server.stop)

    def start_server() -> bool:
        try:
            server.start()
            return True
        except OSError as e:
            log.error(f"Could not start the web workflows on {server.host}:{server.port}: {e}")
            return False

    if start:
        start_server()

    toggle = QAction("Enable Web Workflows", win)
    toggle.setCheckable(True)
    toggle.setChecked(server.is_running())
    toggle.setToolTip(
        "Serve the workflow pages (Cells on gel, ...) to a browser"
        + (" on this computer" if server.local_only else f" on the network ({server.host})")
    )
    open_page = QAction("Open Web Workflows in Browser", win)
    open_page.setEnabled(server.is_running())

    opening = [""]  # the page the browser is opened at when the pages are turned on

    def on_toggled(checked: bool) -> None:
        if checked and not server.is_running() and not start_server():
            toggle.setChecked(False)
            QMessageBox.warning(
                win, "Web Workflows", f"Could not start on port {server.port}: another program may be using it."
            )
        elif not checked:
            server.stop()
        open_page.setEnabled(server.is_running())
        if checked and server.is_running():
            webbrowser.open(server.url + opening[0])

    def open_workflow(path: str, name: Optional[str], again: bool) -> str:
        """Open a workflow's page, turning the pages on first when they are off, and not a second time while
        one is open in a browser (unless again). Says what happened: "opened", "open" (it already was), or
        "failed" (the pages could not be started)."""
        if server.is_running():
            if not again and server.page_open(name):
                return "open"
            webbrowser.open(server.url + path)
            return "opened"
        opening[0] = path
        try:
            toggle.setChecked(True)  # starts the server and opens the browser, or says why it cannot
        finally:
            opening[0] = ""
        return "opened" if server.is_running() else "failed"

    toggle.toggled.connect(on_toggled)
    open_page.triggered.connect(lambda: webbrowser.open(server.url))
    # The acquisition tabs' "Use Workflow" switch: it hands the tab's acquisition over to the workflow's page
    # and opens it (the list of workflows, once there are several).
    only = next(iter(server.workflows.values())) if len(server.workflows) == 1 else None
    path = f"w/{only.name}/" if only is not None else ""
    title = only.title if only is not None else "workflow"
    name = only.name if only is not None else None
    tooltip = (
        f"Run this tab's acquisition from the {title} page, which opens in the browser (the start button "
        "below opens it again). "
        + (f"{only.description} " if only is not None else "")
        + "The tab defines what is imaged; the page defines how the workflow runs, and starts it. Turning this "
        "on also turns Laser AF on and sets the z-stack to From Center, as the workflow needs them."
    )
    for tab in (getattr(win, "wellplateMultiPointWidget", None), getattr(win, "flexibleMultiPointWidget", None)):
        if hasattr(tab, "set_workflow_opener"):
            tab.set_workflow_opener(lambda again=False: open_workflow(path, name, again), title, tooltip)

    settings_menu = next((a.menu() for a in menu_bar.actions() if a.text() == "Settings"), None)
    if settings_menu is not None:
        settings_menu.addSeparator()
        settings_menu.addAction(toggle)
        settings_menu.addAction(open_page)
    return server
