"""Which planned planes of a run exist, found by looking for their files.

A plane is counted when its file exists; nothing is ever read here. While a run is going the scan is kept
cheap: it watches the FOV being imaged, a few FOVs ahead, and spends a small budget of file checks on the
other FOVs that are not complete. When the run's .done file appears, every plane still missing is checked
once, so the final count is exact.
"""

import logging
import os
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

from control.plate_viewer.run_reader import RunPlan, plane_file

log = logging.getLogger(__name__)

DONE_NAME = ".done"


class Progress:
    HOT_AHEAD = 3  # FOVs after the one being imaged that are looked at on every pass

    def __init__(self, plan: RunPlan, reader, *, clock: Callable[[], float] = time.time):
        self._plan = plan
        self._reader = reader  # gives layout(): the array layout, or None before the first image
        self._clock = clock
        self._nc = len(plan.channels)
        self._have = np.zeros((plan.n_visits, self._nc, plan.nz), dtype=bool)
        self._count = np.zeros(plan.n_visits, dtype=np.int32)
        self._changed = np.zeros(plan.n_visits, dtype=np.int64)  # the revision of each visit's last change
        self._rev = 0
        self._found = 0
        self._newest: Optional[Tuple[int, int, int, int]] = None  # (file time in ns, visit, z, c)
        self._last_new: Optional[float] = None
        self._ended = False
        self._complete = False
        self._current_t = -1
        self._frontier_t = -1
        self._frontier = 0  # flat FOV index of the FOV being imaged, within the newest started time point
        self._swept = -1  # the last visit the sweep looked at
        self._lock = threading.Lock()

    # ---- reading the state ----

    @property
    def ended(self) -> bool:
        return self._ended

    @property
    def complete(self) -> bool:
        """The run has ended and every planned plane has been looked for since."""
        return self._complete

    def count(self, visit: int) -> int:
        return int(self._count[visit])

    def has(self, well_i: int, fov: int, t: int, c: int, z: int) -> bool:
        return bool(self._have[self._visit(well_i, fov, t), c, z])

    def planes_of(self, well_i: int, fov: int, t: int) -> np.ndarray:
        """Which planes of the FOV at time point t exist, as a (channel, z) array of booleans (a copy)."""
        with self._lock:
            return self._have[self._visit(well_i, fov, t)].copy()

    def _visit(self, well_i: int, fov: int, t: int) -> int:
        return t * self._plan.n_fovs + self._plan.fov_index.index((well_i, fov))

    def snapshot(self, since: int) -> dict:
        """The state, with the visits whose count changed after revision `since` ([[visit, count], ...])."""
        plan = self._plan
        layout = self._reader.layout()
        with self._lock:
            changed = np.flatnonzero(self._changed > since)
            newest = None
            if self._newest is not None:
                _, visit, z, c = self._newest
                t, flat = divmod(visit, plan.n_fovs)
                well_i, fov = plan.fov_index[flat]
                newest = {"t": t, "well": well_i, "fov": fov, "c": c, "z": z}
            return {
                "rev": self._rev,
                "state": "ended" if self._ended else ("acquiring" if self._found else "waiting"),
                "live": bool(layout.live) if layout is not None else True,
                "frame": (
                    {"height": layout.height, "width": layout.width, "dtype": layout.dtype}
                    if layout is not None
                    else None
                ),
                "planes_found": self._found,
                "planes_planned": plan.n_visits * plan.planes_per_visit,
                "current_t": self._current_t,
                "newest": newest,
                "seconds_since_new_plane": None if self._last_new is None else self._clock() - self._last_new,
                "changes": [[int(v), int(self._count[v])] for v in changed],
            }

    # ---- scanning ----

    def run_forever(self, stop: threading.Event, interval_s: float = 0.5) -> None:
        """Scan until the run has ended and been read exactly, or until stop is set."""
        while not stop.is_set() and not self._complete:
            try:
                self.scan()
            except Exception:
                log.exception("scanning %s failed", self._plan.folder)
            stop.wait(interval_s)

    def scan(self, budget: Optional[int] = 300) -> int:
        """One pass. Returns the number of planes found. budget limits the file checks spent on FOVs other
        than the one being imaged and the few after it (None: no limit)."""
        plan = self._plan
        try:
            names = os.listdir(plan.folder)
        except OSError:
            names = []
        ended = DONE_NAME in names
        started = sorted({int(n) for n in names if n.isdigit() and int(n) < plan.nt})
        self._current_t = started[-1] if started else -1
        layout = self._reader.layout()

        if layout is None or (not layout.live and not ended):
            # nothing to look for yet, or a layout whose files are rewritten while the run goes on
            if ended:
                self._ended = self._complete = True
            return 0
        if ended:
            incomplete = np.flatnonzero(self._count < plan.planes_per_visit)
            found = sum(self._check(int(v), layout, probe=False)[0] for v in incomplete)
            self._ended = self._complete = True
            return found
        if not started:
            return 0

        n_fovs, per_visit = plan.n_fovs, plan.planes_per_visit
        t = self._current_t
        if t != self._frontier_t:
            self._frontier_t, self._frontier = t, 0
        base = t * n_fovs
        found = 0

        # the FOV being imaged: step over the ones that are complete
        while self._frontier < n_fovs:
            found += self._check(base + self._frontier, layout, probe=False)[0]
            if self._count[base + self._frontier] < per_visit:
                break
            self._frontier += 1
        # the next few: if one of them has started, the run has moved on
        hot = {base + self._frontier} if self._frontier < n_fovs else set()
        ahead = range(self._frontier + 1, min(self._frontier + 1 + self.HOT_AHEAD, n_fovs))
        for flat in ahead:
            hot.add(base + flat)
            found += self._check(base + flat, layout, probe=True)[0]
        for flat in reversed(ahead):
            if self._count[base + flat]:
                self._frontier = flat
                break

        # the rest: FOVs that are not complete, in the time points that have started
        candidates = [
            int(v)
            for s in started
            for v in s * n_fovs + np.flatnonzero(self._count[s * n_fovs : (s + 1) * n_fovs] < per_visit)
            if int(v) not in hot
        ]
        if candidates:
            first = next((i for i, v in enumerate(candidates) if v > self._swept), 0)
            left = budget
            for v in candidates[first:] + candidates[:first]:
                if left is not None and left <= 0:
                    break
                new, checks = self._check(v, layout, probe=True)
                self._swept = v
                found += new
                if left is not None:
                    left -= checks
                if new and base + self._frontier < v < base + n_fovs:
                    self._frontier = v - base  # imaged out of the planned order: watch that FOV from now on
        return found

    def _check(self, visit: int, layout, probe: bool) -> Tuple[int, int]:
        """Look for the missing planes of a visit. With probe, an empty visit costs one check: its first
        plane (channel 0, z 0, the first to be imaged) and the others only if that one is there.
        Returns (planes found, file checks made)."""
        plan = self._plan
        t, flat = divmod(visit, plan.n_fovs)
        well_i, fov = plan.fov_index[flat]
        have = self._have[visit]
        seen: Dict[str, Optional[int]] = {}
        checks = 0
        new: List[Tuple[int, int, int]] = []  # (c, z, file time)

        def look(c: int, z: int) -> bool:
            nonlocal checks
            path = plane_file(plan, layout, well_i, fov, t, c, z)
            if path not in seen:
                checks += 1
                try:
                    seen[path] = os.stat(path).st_mtime_ns
                except OSError:
                    seen[path] = None
            if seen[path] is None:
                return False
            new.append((c, z, seen[path]))
            return True

        if probe and not self._count[visit] and not look(0, 0):
            return 0, checks
        for c in range(self._nc):
            for z in range(plan.nz):
                if not have[c, z] and not (new and new[0][:2] == (c, z)):
                    look(c, z)
        if new:
            with self._lock:
                for c, z, when in new:
                    have[c, z] = True
                    key = (when, visit, z, c)
                    if self._newest is None or key > self._newest:
                        self._newest = key
                self._count[visit] = int(have.sum())
                self._found += len(new)
                self._rev += 1
                self._changed[visit] = self._rev
                self._last_new = self._clock()
        return len(new), checks
