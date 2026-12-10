"""Per-line readiness of laser engine v2 from one STAT? reply (+ the engine's own 560 nm source on DF). Pure, no I/O."""

import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Dict, Iterable, Optional, Tuple


class LineState(IntEnum):
    READY = 0
    STARTING = 1  # enabled and ramping / source starting / engine readbacks not up yet
    WARMING_UP = 2  # TEC off, not answering, or not at its set-point yet (or TOK low)
    OFF = 3  # armed, line not enabled
    NOT_ARMED = 4
    PAUSED = 5  # cover open (the firmware resumes paused lines itself)
    SOURCE_OFF = 6  # 560 line enabled, its source is off
    NEEDS_KEY = 7  # 560 source: key must be turned OFF then ON
    NOT_CONFIGURED = 8  # 560 source not configured in this build / not found
    BLOCKED = 9  # TOK lost on this line: latched until FAULT:RESET
    FAULT = 10  # engine fault latched / 560 source fault or not responding
    UNUSED = 11  # nothing on this line in this variant


ERROR_STATES = frozenset({LineState.BLOCKED, LineState.FAULT})
REFUSE_STATES = ERROR_STATES | {LineState.NEEDS_KEY, LineState.NOT_CONFIGURED}
SOURCE_560_LINE = 3
TEC_READY_TOL_C = 3.0  # a line is READY only with its TEC on and within this of its set-point
HEATER_READY_TOL_C = 0.5  # 400R / 400HP: the line-3 heater, held tighter than the TECs
M207_VARIANTS = ("400R", "400HP")
M207_LINE, M207_CH2_INDEX = 3, 5  # 400R / 400HP: line 3 has a second channel (the heater), the sixth STAT? tec entry


@dataclass(frozen=True)
class SourceStatus:
    link_ok: bool
    ready: bool = False
    starting: bool = False
    off: bool = False
    needs_key: bool = False
    fault: bool = False
    detail: str = ""
    power_mw: float = 0.0
    settled: bool = True  # False while the source is still moving to the requested power (decided by the engine)


@dataclass(frozen=True)
class LineInfo:
    key: str
    line: int
    label: str
    kind: str
    state: LineState
    reason: str
    target: float
    now: float
    max: float
    gate: bool = False  # firmware gate held on without a TTL (LINE<n>:GATE 1)
    tec_drifted: bool = False  # WARMING_UP only because the TEC of a line that is on is off its set-point: it recovers

    @property
    def is_ready(self) -> bool:
        return self.state == LineState.READY

    @property
    def is_error(self) -> bool:
        return self.state in ERROR_STATES

    @property
    def display_state(self) -> LineState:
        return self.state


@dataclass(frozen=True)
class EngineV2Status:
    channels: Dict[str, LineInfo]
    armed: bool
    suspended: bool
    interlock_ok: bool
    fault_names: Tuple[str, ...]
    last_event: str
    variant: str
    timestamp_s: float
    shutter_open: Optional[bool] = None  # the DF shutter as STAT? reports it; None: this variant has no shutter

    def is_ready_for(self, keys: Iterable[str]) -> bool:
        return all(k in self.channels and self.channels[k].is_ready for k in keys)

    def any_error(self) -> bool:
        return any(info.is_error for info in self.channels.values())


def is_560_line(stat: dict, line: int) -> bool:
    return stat.get("var") == "DF" and line == SOURCE_560_LINE


def _source_state(source: Optional[SourceStatus]) -> Tuple[LineState, str]:
    if source is None or not source.link_ok:
        return LineState.FAULT, "560 nm source not responding"
    if source.needs_key:
        return LineState.NEEDS_KEY, "turn the 560 key OFF then ON"
    if source.fault:
        return LineState.FAULT, f"560 nm source fault {source.detail}".strip()
    if source.ready:
        if not source.settled:
            return LineState.STARTING, "560 nm source settling to its set-point"
        return LineState.READY, ""
    if source.off:
        return LineState.SOURCE_OFF, "560 nm source off"
    return LineState.STARTING, f"560 nm source starting {source.detail}".strip()


def line_tecs(stat: dict, line: int) -> list:
    """The STAT? tec entries a line depends on: its own, and on 400R / 400HP the heater for line 3. {} for one the engine
    does not report (the heater: firmware before 2026-11-08): nothing is known about it, so it is not ready."""
    tecs = stat.get("tec") or []
    heater = line == M207_LINE and stat.get("var") in M207_VARIANTS
    return [tecs[i] if i < len(tecs) else {} for i in [line - 1] + ([M207_CH2_INDEX] if heater else [])]


def _tec_drifted(stat: dict, n: int) -> bool:
    """Every TEC of line n is on and answering: what _tec_wait_reason waits for is only a temperature."""
    return all(
        tec.get("out") != 0 and tec.get("present") and tec.get("t") is not None and tec.get("set") is not None
        for tec in line_tecs(stat, n)
    )


def _tec_wait_reason(stat: dict, n: int) -> str:
    """Why line n is not at temperature; "" when it is. TOK cannot tell: it is the module's absolute limits,
    so it reads OK with the TEC off and with the heater still cold."""
    if not stat["lines"][n - 1]["tok_req"]:
        return ""
    for i, tec in enumerate(line_tecs(stat, n)):
        name = f"L{n} heater" if i else f"L{n} TEC"
        if tec.get("out") == 0:
            return f"{name} is off"
        t, target = tec.get("t"), tec.get("set")
        if not tec:
            return f"{name} not reported: update the engine firmware"
        if not tec.get("present") or t is None or target is None:
            return f"{name} not answering"
        if abs(t - target) > (HEATER_READY_TOL_C if i else TEC_READY_TOL_C):
            return f"{name} at {t:.1f} C, set-point {target:.1f} C"
    return ""


def _line_state(stat: dict, i: int, ln: dict, system_faults, source, has_source) -> Tuple[LineState, str]:
    inputs = stat["in"]
    n = i + 1
    if ln["kind"] == "NONE":
        return LineState.UNUSED, ""
    if system_faults:
        return LineState.FAULT, "engine fault: " + ", ".join(system_faults) + " - FAULT:RESET"
    if ln["blocked"]:
        return LineState.BLOCKED, f"L{n} TEC left its window (TOK lost) - FAULT:RESET"
    if is_560_line(stat, n) and not has_source:
        return LineState.NOT_CONFIGURED, "560 nm source not configured"
    if not inputs.get("exp_ok", 1):
        return LineState.STARTING, "engine readbacks not available yet"
    if stat.get("suspended") or not inputs.get("interlock_ok", 1):
        return LineState.PAUSED, "cover open - lines resume when it closes"
    if not stat["armed"]:
        return LineState.NOT_ARMED, "not armed"
    if ln["st"] == "OFF":
        if is_560_line(stat, n):
            src_state, src_reason = _source_state(source)
            if src_state in REFUSE_STATES:  # key not cycled / source fault: say so before anyone enables line 3
                return src_state, src_reason
        if ln["tok_req"] and not inputs["tok"][i]:
            return LineState.WARMING_UP, f"L{n} TEC not in window yet"
        waiting = _tec_wait_reason(stat, n)
        if waiting:
            return LineState.WARMING_UP, waiting
        return LineState.OFF, "line not enabled"
    if ln["st"] == "RAMP":
        return LineState.STARTING, "ramping to set-point"
    waiting = _tec_wait_reason(stat, n)
    if waiting:
        return LineState.WARMING_UP, waiting  # the line stays on; it is not READY until its TEC is back
    if is_560_line(stat, n):
        return _source_state(source)
    return LineState.READY, ""


def parse_status(
    stat: dict, source: Optional[SourceStatus] = None, has_source: bool = False, timestamp_s: float = 0.0
) -> EngineV2Status:
    system_faults = [
        f for f in stat.get("fault_names", []) if f != "TOK_LOST"
    ]  # TOK_LOST is per line (the blocked flag)
    channels = {}
    for i, ln in enumerate(stat["lines"]):
        state, reason = _line_state(stat, i, ln, system_faults, source, has_source)
        key = f"L{i + 1}"
        channels[key] = LineInfo(
            key=key,
            line=i + 1,
            label=ln["label"],
            kind=ln["kind"],
            state=state,
            reason=reason,
            target=float(ln["target"] or 0.0),
            now=float(ln["now"] or 0.0),
            max=float(ln["max"] or 0.0),
            gate=bool(ln.get("gate", 0)),
            tec_drifted=state == LineState.WARMING_UP and ln["st"] == "ON" and _tec_drifted(stat, i + 1),
        )
    shutter = stat.get("shutter") or {}
    return EngineV2Status(
        channels=channels,
        armed=bool(stat["armed"]),
        suspended=bool(stat.get("suspended")),
        interlock_ok=bool(stat["in"].get("interlock_ok", 1)),
        fault_names=tuple(stat.get("fault_names", [])),
        last_event=str(stat.get("last_event", "")),
        variant=str(stat.get("var", "")),
        timestamp_s=timestamp_s or time.time(),
        shutter_open=bool(shutter.get("open")) if shutter.get("present") else None,
    )
