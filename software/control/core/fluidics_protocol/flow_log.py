"""Per-sequence flow for the focus log (`imaging.focus_log_flow: true`, with `imaging.focus_log`).

The first flow sensor is listened to for the whole run, together with the syringe pump's own word on whether it
is moving and the volume of each draw it dispatches. Nothing is commanded and nothing is judged: the numbers go
into the `after` row of the sequence in focus_log.csv, and a low ratio never fails or holds anything (a sensor
calibrated for water reads about 0.55-0.6 x commanded on SSC).

A stroke is a span in which the pump says it is moving. A stroke that moved less than MIN_DRAW_UL through the
sensor and averaged less than MIN_DRAW_RATE is not a draw through the flow cell (a dispense to waste, or a
blocked line) and is left out. Per sequence:

  flow_draws           draws through the sensor
  flow_measured_ul     the sensor's volume over those draws, raw reading, positive in the draw direction
  flow_mean_ul_min     flow_measured_ul over the time the draws took
  flow_commanded_ul    what the pump was told to draw (every extract it dispatched in the sequence)
  flow_ratio           flow_measured_ul / flow_commanded_ul
  flow_post_window_s   how long the sensor was watched after the last draw ended: up to POST_WINDOW_S, less
                       when the sequence ended first
  flow_post_inflow_ul  the volume that still came in during that window, in the draw direction (>= 0): a line
                       holding suction after the draw

Names, units and thresholds follow the external flow logger's per-draw summary (measured_ul, mean_ul_min,
commanded_ul, ratio, post_window_s, post_inflow_ul). Qt-free; sample() and draw() are called from the sensor's
and the engine's threads, take() from the engine's thread at a sequence boundary."""

import threading
from typing import Dict, Optional

POST_WINDOW_S = 30.0  # inflow after a draw is looked for in this window
MIN_DRAW_UL = 3.0  # a stroke that moved less than this through the sensor ...
MIN_DRAW_RATE = 15.0  # ... and averaged less than this (uL/min) is not a draw through the flow cell

COLUMNS = (
    "flow_draws",
    "flow_measured_ul",
    "flow_mean_ul_min",
    "flow_commanded_ul",
    "flow_ratio",
    "flow_post_window_s",
    "flow_post_inflow_ul",
)


class SequenceFlow:
    """The flow of the sequence in progress; take() gives its columns and starts the next one."""

    def __init__(self):
        self._lock = threading.Lock()
        self._last: Optional[tuple] = None  # (timestamp, flow_ul_min) of the last valid sample
        self._moving = False
        self._stroke_ul = 0.0
        self._stroke_s = 0.0
        self._reset()

    def _reset(self) -> None:
        self._draws = 0
        self._measured_ul = 0.0
        self._draw_s = 0.0
        self._commanded_ul = 0.0
        self._post_s: Optional[float] = None  # None: no draw has ended in this sequence yet
        self._post_inflow_ul = 0.0

    def draw(self, volume_ul: float) -> None:
        """The pump dispatched an extract of this volume."""
        with self._lock:
            self._commanded_ul += float(volume_ul)

    def sample(self, flow_ul_min: Optional[float], timestamp: float, moving: Optional[bool]) -> None:
        """One sensor reading (None: invalid), and whether the pump is moving now."""
        with self._lock:
            moving = bool(moving)
            if flow_ul_min is not None and self._last is not None:
                t0, f0 = self._last
                dt = timestamp - t0
                if dt > 0:
                    ul = 0.5 * (f0 + float(flow_ul_min)) * dt / 60.0
                    if self._moving or moving:  # the interval belongs to the stroke it touches
                        self._stroke_ul += ul
                        self._stroke_s += dt
                    elif self._post_s is not None and self._post_s < POST_WINDOW_S:
                        self._post_s += dt
                        self._post_inflow_ul += max(0.0, ul)
            if self._moving and not moving:
                self._end_stroke()
            self._moving = moving
            if flow_ul_min is not None:
                self._last = (timestamp, float(flow_ul_min))

    def _end_stroke(self) -> None:
        ul, s = self._stroke_ul, self._stroke_s
        self._stroke_ul = self._stroke_s = 0.0
        mean = ul / s * 60.0 if s > 0 else 0.0
        if abs(ul) < MIN_DRAW_UL and abs(mean) < MIN_DRAW_RATE:
            return  # not through the sensor: the window after the last draw, if any, goes on
        self._draws += 1
        self._measured_ul += ul
        self._draw_s += s
        self._post_s, self._post_inflow_ul = 0.0, 0.0

    def take(self) -> Dict[str, str]:
        """The finished sequence's columns (blank where there is nothing to say); the next sequence starts."""
        with self._lock:
            if self._moving:  # cannot be at a sequence boundary; count what the stroke has so far
                self._end_stroke()
            out = {column: "" for column in COLUMNS}
            out["flow_draws"] = str(self._draws)
            if self._commanded_ul > 0:
                out["flow_commanded_ul"] = f"{self._commanded_ul:.1f}"
            if self._draws:
                out["flow_measured_ul"] = f"{self._measured_ul:.1f}"
                if self._draw_s > 0:
                    out["flow_mean_ul_min"] = f"{self._measured_ul / self._draw_s * 60.0:.1f}"
                if self._commanded_ul > 0:
                    out["flow_ratio"] = f"{self._measured_ul / self._commanded_ul:.3f}"
                out["flow_post_window_s"] = f"{min(self._post_s or 0.0, POST_WINDOW_S):.1f}"
                out["flow_post_inflow_ul"] = f"{self._post_inflow_ul:.2f}"
            self._reset()
            return out


class FlowWatch:
    """SequenceFlow fed from a FluidicsPort for the length of a run. `available` is False without a flow
    sensor: take() then gives blank columns."""

    def __init__(self, fluidics):
        self._flow = SequenceFlow()
        self._unsubscribe = []
        on_sample = lambda flow_ul_min, timestamp: self._flow.sample(flow_ul_min, timestamp, fluidics.pump_moving())
        sensor = fluidics.subscribe_flow(on_sample)
        self.available = sensor is not None
        if not self.available:
            return
        self._unsubscribe.append(sensor)
        draws = fluidics.subscribe_draws(self._flow.draw)
        if draws is not None:
            self._unsubscribe.append(draws)

    def take(self) -> Dict[str, str]:
        return self._flow.take() if self.available else {column: "" for column in COLUMNS}

    def close(self) -> None:
        unsubscribe, self._unsubscribe = self._unsubscribe, []
        for stop in unsubscribe:
            try:
                stop()
            except Exception:
                pass
