"""Cells on gel: image cells that sit at a height above the coverslip which changes over the sample.

The page walks through the three steps: set the acquisition up in Squid, survey the sample (a map of where the
cells are, in minutes), image it. It shows the map as it fills in, what every FOV focused on, and the issues
of the run as soon as they can be seen.

The acquisition itself is Squid's own, with its sample plane search on (control.core.sample_plane_search):
this module starts it, stops it, and reads its record (sample_plane_search.csv) as it is written. It talks to
Squid through a host object, so it can be tested without a microscope:

    setup() -> dict      what the acquisition tab is set up to do, and "problems": why it cannot start
    start(params, survey_only, map_path, tab=None)
                                            start it (raises WorkflowError with the reason when it cannot). tab
                                            is the acquisition tab the page read its setup from: the host starts
                                            that tab's acquisition or none, and checks in the same step that the
                                            tab is still handed over to this page and has no problems
    abort()
    in_progress() -> bool
    progress() -> dict or None              the running acquisition's counts
    folder() -> str or None                 the folder of the latest acquisition. It names the acquisition:
                                            no two have the same
    plan() -> {region: [[x_mm, y_mm], ...]} the FOVs the acquisition would visit

and, when the host has them (the map is drawn without):

    plate() -> dict or None                 the well plate: format, rows, cols, well_size_mm, shape and
                                            wells {name: [x_mm, y_mm]}, every well of it, selected or not
    fov_mm() -> float or None               the width of a FOV
    set_search(params)                      the search settings were changed on the page
"""

import collections
import csv
import io
import os
import threading
import zlib
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import yaml
from scipy.spatial import cKDTree

import squid.logging
from control.core import sample_plane_search as sps
from control.core.sample_plane_search import SamplePlaneSearchParams
from control.web.server import Response, Workflow, WorkflowError

# What the page can change. The other settings of the search keep this computer's values.
EDITABLE = ("channel", "min_um", "max_um", "step_um", "survey_spacing_mm", "survey_max_per_region")


class _Record:
    """The rows of one sample_plane_search.csv, read a piece at a time as the acquisition writes it."""

    def __init__(self, folder: str):
        self.folder = folder
        self.path = os.path.join(folder, sps.CSV_NAME)
        self.rows: List[dict] = []
        self._offset = 0
        self._header: Optional[List[str]] = None
        self._stack: Optional[dict] = None

    def update(self) -> None:
        try:
            size = os.path.getsize(self.path)
        except OSError:
            return
        if size < self._offset:  # another file under the same name
            self.rows, self._offset, self._header = [], 0, None
        if size == self._offset:
            return
        with open(self.path, "rb") as f:
            f.seek(self._offset)
            data = f.read()
        end = data.rfind(b"\n") + 1  # a last line still being written waits for the next read
        if end == 0:
            return
        self._offset += end
        for values in csv.reader(io.StringIO(data[:end].decode("utf-8", errors="replace"), newline="")):
            if self._header is None:
                self._header = values
                continue
            row = sps.parse_row(dict(zip(self._header, values)))
            if row is not None:
                self.rows.append(row)

    def n_found(self) -> int:
        return sum(r["outcome"] == sps.FOUND and r["reference_ok"] for r in self.rows)

    def stack(self) -> Optional[dict]:
        """The z-stack this acquisition took at every FOV, from its acquisition.yaml; None until that is there."""
        if self._stack is None:
            try:
                with open(os.path.join(self.folder, "acquisition.yaml"), encoding="utf-8") as f:
                    z = (yaml.safe_load(f) or {}).get("z_stack") or {}
                self._stack = stack_for_page(int(z["nz"]), 1000 * float(z["delta_z_mm"]), str(z.get("config", "")))
            except (OSError, KeyError, TypeError, ValueError, yaml.YAMLError):
                return None
        return self._stack


LOOKS_KEPT = 48
OPENED_KEPT = 8  # earlier acquisitions that pages have opened


def _record_id(folder: str) -> str:
    """What the page calls an acquisition by: short, and the same for the same folder."""
    return f"{zlib.crc32(folder.encode()):08x}"


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


_BEYOND = object()  # what a FOV says whose cells are above or below the search range


def stack_for_page(nz: int, dz_um: float, config: str) -> dict:
    """A z-stack as the page shows it: its planes, and how far below and above the plane found it reaches."""
    centred = config.upper() == "FROM CENTER"
    low = -abs(dz_um) * round((nz - 1) / 2.0) if centred else 0.0  # as MultiPointWorker places it
    return {
        "nz": nz,
        "dz_um": abs(dz_um),
        "from": "center" if centred else "bottom",
        "low_um": low,
        "high_um": low + abs(dz_um) * (nz - 1),
    }


def _for_page(index: int, row: dict) -> dict:
    return {
        "i": index,
        "time": row["time"],
        "phase": row.get("phase", sps.RUN),
        "t": row["time_point"],
        "region": row["region"],
        "fov": row["fov"],
        "x": row["x_mm"],
        "y": row["y_mm"],
        "outcome": row["outcome"],
        "h": row["height_um"],
        "pred": row["predicted_um"],
        "method": row.get("method", ""),
        "n": row["n_frames"],
        "s": row["search_time_s"],
        "pm": row["peak_metric"],
        "ref_ok": row["reference_ok"],
        "thumb": row.get("thumbnail", ""),
        # The camera counts its values stand for (sps.encode_picture); None: a picture of an earlier version,
        # stretched when it was saved.
        "lo": row.get("thumbnail_low"),
        "hi": row.get("thumbnail_high"),
        "ch": row.get("channel") or "",
        "hs": row["heights_um"],
        "ms": row["metrics"],
    }


class GelWorkflow(Workflow):
    name = "gel"
    title = "Cells on gel"
    description = (
        "Cells at a height above the coverslip that changes over the sample. Surveys where they are, then "
        "images every FOV at its own plane."
    )
    static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

    def __init__(self, host, params: Optional[SamplePlaneSearchParams] = None):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._host = host
        self._lock = threading.RLock()
        self._params = params or sps.default_params()
        # What a page has on show is that page's: the latest acquisition, or an earlier one it opened. A page
        # says which with every question and command (show: the id of the record it opened, "" for the
        # latest), so that two browsers can look at different acquisitions.
        self._latest: Optional[_Record] = None
        self._opened: "collections.OrderedDict[str, _Record]" = collections.OrderedDict()
        self._mode: Optional[str] = None  # "survey" or "image": what the running acquisition was started as
        self._was_running = False
        self._last_finished: Optional[str] = None  # how the last acquisition this page saw ended
        self._plan: Optional[dict] = None  # the last plan made, kept until what it was made from changes
        # The survey an acquisition was started from, and that acquisition's folder: the page goes on showing
        # the survey's FOVs under it.
        self._map: Optional[_Record] = None
        self._map_for: Optional[str] = None
        self._surface: Optional[tuple] = None  # the last surface made, and what it was made from
        # Looks: single frames of FOVs not visited, taken when the person clicks them (see look()). Kept here
        # only, the last LOOKS_KEPT of them: (acquisition folder, region, fov) -> picture and what it is of.
        self._looks: "collections.OrderedDict[tuple, dict]" = collections.OrderedDict()
        self._look_n = 0
        self._looking = threading.Lock()  # one at a time: there is one stage

    # ------------------------------------------------------------------ questions

    def get(self, endpoint: str, query: Dict[str, str]) -> Any:
        show = query.get("show", "")
        if endpoint == "state":
            return self.state(int(query.get("rows", 0) or 0), query.get("record", ""), show)
        if endpoint == "plan":
            return self.plan()
        if endpoint == "surface":
            return self.surface(show)
        if endpoint == "look":
            with self._lock:
                record = self._shown(show)
                folder = record.folder if record is not None else None
                look = self._looks.get((folder, query.get("region", ""), _int(query.get("fov"))))
            if look is None:
                raise WorkflowError("No such picture", 404)
            return Response(look["jpeg"], "image/jpeg")
        if endpoint == "thumbnail":
            return self._thumbnail(query.get("name", ""), show)
        if endpoint == "csv":
            return self._csv(show)
        return super().get(endpoint, query)

    def _shown(self, show: str = "") -> Optional[_Record]:
        """The record a page has on show: the earlier acquisition it opened (show: that record's id), or the
        latest acquisition. An opened one that is no longer kept counts as the latest: the page sees which it
        got in the answer. With the lock held."""
        record = self._opened.get(show) if show else None
        if record is None:
            return self._latest
        self._opened.move_to_end(show)
        return record

    def _see_latest(self, running: bool) -> Optional[str]:
        """Take the latest acquisition's record as the latest one here, and give its folder. With the lock held."""
        folder = self._host.folder()
        if folder and (self._latest is None or self._latest.folder != folder):
            if os.path.isfile(os.path.join(folder, sps.CSV_NAME)) or running:
                self._latest = _Record(folder)
        return folder

    def _record_by_id(self, record_id: str) -> Optional[_Record]:
        """The record of that id, if a page can have it on show now. With the lock held."""
        if self._latest is not None and _record_id(self._latest.folder) == record_id:
            return self._latest
        return self._opened.get(record_id)

    def plan(self) -> dict:
        """The FOVs the acquisition would visit, the ones its survey would, and the plate they are on."""
        regions = {str(k): [[float(c[0]), float(c[1])] for c in v] for k, v in self._host.plan().items()}
        plate = self._host.plate() if hasattr(self._host, "plate") else None
        fov_mm = self._host.fov_mm() if hasattr(self._host, "fov_mm") else None
        spacing, most = self._params.survey_spacing_mm, self._params.survey_max_per_region
        version = _plan_version(regions, (plate or {}).get("format"), (plate or {}).get("wells"), fov_mm, spacing, most)
        if self._plan is None or self._plan["version"] != version:
            survey = sps.survey_plan(regions, spacing, most)
            self._plan = {
                "version": version,
                "regions": regions,
                "survey": survey,
                # in how many regions the limit spread the survey FOVs further apart than the spacing asks
                "survey_limited": sum(
                    most > 0 and len(sps.survey_fovs(regions[name], spacing)) > len(fovs)
                    for name, fovs in survey.items()
                ),
                "plate": plate,
                "fov_mm": fov_mm,
            }
        return self._plan

    def surface(self, show: str = "") -> dict:
        """The height of the cells at every FOV of the plan, as the record on show has it: where they were
        found, that height; where the FOV was not visited, the height of the surface through the FOVs found in
        its region (sps.height_surface); nothing where a FOV was visited and the cells were not found, where
        nothing was found near, or where the nearest FOV that says anything says the cells are beyond the
        search range. For the map's tint and its contour lines."""
        with self._lock:
            plan = self.plan()
            record = self._shown(show)
            rows = list(record.rows) if record is not None else []
            if record is not None and self._map is not None and record.folder == self._map_for:
                rows = [r for r in self._map.rows if r.get("phase") == sps.SURVEY] + rows
            reach = max(3.0, 1.5 * self._params.survey_spacing_mm)
            key = (plan["version"], record.folder if record else "", len(rows), reach)
            if self._surface is not None and self._surface[0] == key:
                return self._surface[1]
            # What each place said last: a height, BEYOND (the cells are above or below the range) or nothing.
            said: Dict[str, Dict[Tuple[float, float], Any]] = {}
            for row in rows:
                place = (round(float(row["x_mm"]), 3), round(float(row["y_mm"]), 3))
                value = None
                if row["reference_ok"] and row["outcome"] == sps.FOUND and row["height_um"] is not None:
                    value = float(row["height_um"])
                elif row["reference_ok"] and row["outcome"] in (sps.ABOVE_RANGE, sps.BELOW_RANGE):
                    value = _BEYOND
                said.setdefault(str(row["region"]), {})[place] = value
            regions: Dict[str, List[Optional[float]]] = {}
            for name, fovs in plan["regions"].items():
                places = said.get(name, {})
                found_here = [(x, y, h) for (x, y), h in places.items() if h is not None and h is not _BEYOND]
                if not found_here:
                    continue
                at = np.array([[x, y] for x, y, *_ in fovs], dtype=float)
                heights = sps.height_surface(found_here, at, reach)
                beyond = np.array([place for place, h in places.items() if h is _BEYOND], dtype=float).reshape(-1, 2)
                if len(beyond):  # as near a FOV beyond the range as any found: no height to show
                    to_found = cKDTree([p[:2] for p in found_here]).query(at)[0]
                    heights[cKDTree(beyond).query(at)[0] <= to_found + 1e-6] = np.nan
                values: List[Optional[float]] = []
                for (x, y, *_), height in zip(fovs, heights):
                    place = (round(x, 3), round(y, 3))
                    if place in places:  # visited: what was found there, or nothing
                        values.append(None if places[place] is _BEYOND else places[place])
                    else:
                        values.append(None if np.isnan(height) else round(float(height), 1))
                regions[name] = values
            answer = {"regions": regions}
            self._surface = (key, answer)
            return answer

    def _plan_summary(self) -> dict:
        plan = self.plan()
        return {
            "version": plan["version"],
            "n_fovs": sum(len(points) for points in plan["regions"].values()),
            "regions": {name: len(points) for name, points in plan["regions"].items()},
            "n_survey": sum(len(fovs) for fovs in plan["survey"].values()),
            "n_survey_regions": len(plan["survey"]),
            # the fewest and the most survey FOVs in a region that has any
            "survey_per_region": [
                f(len(fovs) for fovs in plan["survey"].values()) if plan["survey"] else 0 for f in (min, max)
            ],
            "n_survey_limited": plan["survey_limited"],
        }

    def state(self, rows_from: int = 0, record_id: str = "", show: str = "") -> dict:
        """Everything the page shows. rows_from and record_id say which rows the page already has: it gets the
        ones after them, or all of them when another record is on show now. show: the earlier acquisition the
        page opened (its id), "" for the latest."""
        with self._lock:
            setup = self._host.setup()
            if setup.get("search"):  # the settings are Squid's: one changed in its tab shows here
                try:
                    self._params = SamplePlaneSearchParams.from_dict(setup["search"])
                except ValueError:
                    pass
            running = bool(self._host.in_progress())
            if self._was_running and not running:
                self._last_finished = self._mode or "acquisition"
                self._mode = None
            self._was_running = running
            folder = self._see_latest(running)
            record = self._shown(show)
            rows: List[dict] = []
            shown: Dict[str, Any] = {"folder": None, "id": "", "n_rows": 0, "from": 0, "live": False}
            if record is not None:
                record.update()
                this_id = _record_id(record.folder)
                start = rows_from if record_id == this_id and 0 <= rows_from <= len(record.rows) else 0
                rows = [_for_page(i, r) for i, r in enumerate(record.rows[start:], start)]
                shown = {
                    "folder": record.folder,
                    "id": this_id,
                    "n_rows": len(record.rows),
                    "from": start,
                    "live": running and record.folder == folder,
                    "n_found": record.n_found(),
                    "stack": record.stack(),
                }
            return {
                "setup": setup,
                "params": self._params.as_dict(),
                "editable": list(EDITABLE),
                "acquisition": {
                    "running": running,
                    # What Stop names: the acquisition that runs now, and no later one.
                    "run": _record_id(folder) if running and folder else None,
                    "mode": self._mode if running else None,
                    "progress": self._host.progress() if running else None,
                    "last_finished": self._last_finished,
                },
                "plan": self._plan_summary(),
                "shown": shown,
                "rows": rows,
                # The FOVs of the survey this acquisition started from, when that was another acquisition.
                "map": (
                    [_for_page(i, r) for i, r in enumerate(self._map.rows) if r.get("phase") == sps.SURVEY]
                    if record is not None and self._map is not None and record.folder == self._map_for
                    else []
                ),
                "health": sps.health(record.rows if record else [], self._params),
                # Looking at FOVs not visited: whether a click can take a picture now (else why not), and the
                # pictures taken of the acquisition on show.
                "look": {
                    "available": hasattr(self._host, "look"),
                    "refusal": self._look_refusal(setup, running, record),
                    "busy": self._looking.locked(),
                    "looks": [
                        {k: v for k, v in look.items() if k != "jpeg"}
                        for (folder_of, _, _), look in self._looks.items()
                        if record is not None and folder_of == record.folder
                    ],
                },
            }

    def _thumbnail(self, name: str, show: str = "") -> Response:
        with self._lock:
            record = self._shown(show)
            started_from = self._map if record is not None and record.folder == self._map_for else None
        if record is None or not name or os.path.basename(name) != name or not name.endswith(".jpg"):
            raise WorkflowError("No such picture", 404)
        # A FOV of the survey this acquisition started from has its picture in the survey's folder.
        folders = [record.folder] + ([started_from.folder] if started_from is not None else [])
        for folder in folders:
            path = os.path.join(folder, sps.THUMBNAIL_DIR, name)
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    return Response(f.read(), "image/jpeg")
        raise WorkflowError("No such picture", 404)

    def _csv(self, show: str = "") -> Response:
        with self._lock:
            record = self._shown(show)
        if record is None or not os.path.isfile(record.path):
            raise WorkflowError("No record yet", 404)
        with open(record.path, "rb") as f:
            return Response(f.read(), "text/csv; charset=utf-8")

    # ------------------------------------------------------------------ commands

    def post(self, endpoint: str, body: dict) -> Any:
        if endpoint == "params":
            return self.set_params(body)
        tab = str(body.get("tab") or "") or None  # the acquisition tab the page read its setup from
        if endpoint == "survey":
            return self.start("survey", tab=tab)
        if endpoint == "image":
            return self.start("image", map_id=str(body.get("map") or "") or None, tab=tab)
        if endpoint == "abort":
            return self.abort(str(body.get("run") or ""))
        if endpoint == "look":
            return self.look(str(body.get("region", "")), _int(body.get("fov")), str(body.get("show") or ""))
        if endpoint == "open":
            return self.open(str(body.get("folder", "")))
        return super().post(endpoint, body)

    def _look_refusal(self, setup: dict, running: bool, record: Optional[_Record]) -> Optional[str]:
        """Why no FOV of the record a page has on show can be looked at now, or None. With the lock held."""
        if not hasattr(self._host, "look"):
            return "This microscope takes no pictures for this page."
        if running:
            return "An acquisition is running."
        if setup.get("problems"):
            return setup["problems"][0]
        if record is None or record.n_found() == 0:
            return "Survey the sample first: a FOV is looked at at the height the survey gives there."
        if record.folder != self._host.folder():
            return "This is an earlier acquisition: the sample on the stage may be another."
        return None

    def look(self, region: str, fov: int, show: str = "") -> dict:
        """One frame of a FOV that was not visited, in the channel the cells are found in, at the height the
        surface through the FOVs found gives there: what the person sees when they click it on the map after
        a survey. Nothing is searched and nothing is recorded: the FOV stays one that was not visited. The
        stage moves, so not during an acquisition, and one look at a time."""
        if not self._looking.acquire(blocking=False):
            raise WorkflowError("Another FOV is being looked at.", 409)
        try:
            with self._lock:
                setup = self._host.setup()
                record = self._shown(show)
                refusal = self._look_refusal(setup, bool(self._host.in_progress()), record)
                if refusal:
                    raise WorkflowError(refusal, 409)
                folder = record.folder
                fovs = self.plan()["regions"].get(region)
                if fovs is None or not 0 <= fov < len(fovs):
                    raise WorkflowError("No such FOV", 404)
                heights = self.surface(show)["regions"].get(region)
                height = heights[fov] if heights else None
                if height is None:
                    raise WorkflowError("No height is known here: the survey found no cells near this FOV.")
                x_mm, y_mm = fovs[fov][0], fovs[fov][1]
                channel = self._params.channel or next(iter(setup.get("channels") or []), "")
            frame = self._host.look(x_mm, y_mm, float(height), channel)  # seconds: the page goes on meanwhile
            import imageio

            jpeg = io.BytesIO()
            picture, low, high = sps.encode_picture(frame)
            imageio.imwrite(jpeg, picture, format="jpg", quality=sps.PICTURE_JPEG_QUALITY)
            with self._lock:
                self._look_n += 1
                look = {"region": region, "fov": fov, "h": float(height), "ch": channel, "v": self._look_n}
                look.update(lo=round(low, 1), hi=round(high, 1))
                self._looks[(folder, region, fov)] = {**look, "jpeg": jpeg.getvalue()}
                self._looks.move_to_end((folder, region, fov))
                while len(self._looks) > LOOKS_KEPT:
                    self._looks.popitem(last=False)
            return look
        finally:
            self._looking.release()

    def set_params(self, values: dict) -> dict:
        unknown = sorted(set(values) - set(EDITABLE))
        if unknown:
            raise WorkflowError(f"Not a setting of this page: {', '.join(unknown)}")
        try:
            params = SamplePlaneSearchParams.from_dict({**self._params.as_dict(), **values})
        except ValueError as e:
            raise WorkflowError(str(e)) from e
        with self._lock:
            if hasattr(self._host, "set_search"):
                self._host.set_search(params)
            self._params = params
        return {"params": params.as_dict()}

    def start(self, mode: str, map_id: Optional[str] = None, tab: Optional[str] = None) -> dict:
        """Start the survey, or the imaging. map_id: image from the heights of that record (the survey the
        page has on show, by its id) in place of a survey of its own. It is named, not taken from what is on
        show here: the page may show another acquisition than it did when the person looked at the map.
        tab: the acquisition tab the page read its setup from; the host starts that one or none."""
        with self._lock:
            if self._host.in_progress():
                raise WorkflowError("An acquisition is running: stop it first, or wait for it to end.", 409)
            problems = self._host.setup().get("problems") or []
            if problems:
                raise WorkflowError(problems[0])
            map_path, map_record = None, None
            if mode == "survey":
                if self._params.survey_spacing_mm <= 0:
                    raise WorkflowError("Set a survey spacing above 0 to survey.")
            elif map_id:
                self._see_latest(False)  # an acquisition made since a page last asked is the latest by now
                map_record = self._record_by_id(map_id)
                if map_record is None:
                    raise WorkflowError(
                        "The survey this page showed is not the one on show any more: another acquisition has "
                        "been made since. Look at the map again, then start from it.",
                        409,
                    )
                map_record.update()
                if map_record.n_found() == 0:
                    raise WorkflowError("There is no survey on show to start from: survey first.")
                map_path = map_record.path
            self._host.start(self._params, survey_only=mode == "survey", map_path=map_path, tab=tab)
            self._mode, self._was_running, self._last_finished = mode, True, None
            folder = self._host.folder()
            if folder:
                self._latest = _Record(folder)
            self._map, self._map_for = map_record, folder if map_record is not None else None
            self._log.info(f"Cells on gel: started {mode}" + (f" from the map {map_path}" if map_path else ""))
            return {"started": mode, "folder": folder}

    def abort(self, run: str) -> dict:
        """Stop the acquisition the page saw running (run: acquisition.run of the state it had). Another
        one, started after that one ended, is not stopped by a Stop that was meant for the first."""
        with self._lock:
            if not self._host.in_progress():
                raise WorkflowError("No acquisition is running.", 409)
            folder = self._host.folder()
            if not run or not folder or run != _record_id(folder):
                raise WorkflowError(
                    "The acquisition this page showed is over, and another one is running now: it was not "
                    "stopped. Press Stop again to stop the one that runs.",
                    409,
                )
            self._host.abort()
        self._log.info(f"Cells on gel: stop requested from the page for {folder}")
        return {"stopping": True}

    def open(self, folder: str) -> dict:
        """An acquisition that was made before, for the page that asks to show: it names it by the id given
        back (show) from then on. Other pages go on showing what they showed."""
        folder = os.path.normpath(folder.strip().strip('"'))
        if not os.path.isfile(os.path.join(folder, sps.CSV_NAME)):
            raise WorkflowError(
                f"No {sps.CSV_NAME} in that folder: it holds no acquisition with the sample plane search."
            )
        opened = _record_id(folder)
        with self._lock:
            if opened not in self._opened:
                self._opened[opened] = _Record(folder)
            self._opened.move_to_end(opened)
            while len(self._opened) > OPENED_KEPT:
                self._opened.popitem(last=False)
        return {"folder": folder, "id": opened}


def _plan_version(regions: dict, *others) -> str:
    crc = zlib.crc32(repr(others).encode())
    for name, points in regions.items():
        crc = zlib.crc32(repr((name, len(points), points[:1], points[-1:])).encode(), crc)
    return f"{crc:08x}"
