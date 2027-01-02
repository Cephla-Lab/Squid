#!/usr/bin/env python3
"""Xeryon 2-position objective switcher: measure overshoot and settling for a few load / gain settings.

Xeryon tunes each stage with zero load. With objectives on it, MASS = 0 makes the control loop too fast for the load and
the stage can oscillate. Xeryon's manual: raise MASS by about 100 per 100 g of load and start from half the PROP / PRO2.

Nothing is saved, in the controller or in control/Xeryon_settings.txt: put the chosen MASS, PROP and PRO2 in that file by
hand. The rest of that file is used as it is. Close Squid first: it holds the port.

THE STAGE MOVES over its full travel, several times per setting, and a bad setting can oscillate: remove the sample, lower
the objective and keep hands clear. The first setting is also used to find the index, so list the gentlest one first.

Usage (from software/):
    python tools/xeryon_tuner.py
    python tools/xeryon_tuner.py --settings 300:75:45 300:150:90 --speed 40 --output results.json
"""

import argparse
import json
import os
import sys
import threading
import time
from typing import List, NamedTuple, Optional, Sequence

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FAULT_BITS = {
    2: "thermal protection 1",
    3: "thermal protection 2",
    16: "error limit",
    18: "safety timeout",
    21: "position fail",
}
SETTLE_BAND_UM = 10.0
TAIL_MS = 300
INDEX_TIMEOUT_S = 20
GENTLE_SPEED_MM_S = 20


class Setting(NamedTuple):
    """MASS, PROP and PRO2 as written in Xeryon_settings.txt."""

    mass: int
    prop: int
    pro2: int

    def __str__(self):
        return f"MASS={self.mass} PROP={self.prop} PRO2={self.pro2}"


DEFAULT_SETTINGS = ["300:75:45", "300:150:90", "600:75:45", "600:150:90", "200:75:45"]


def parse_setting(text: str) -> Setting:
    try:
        setting = Setting(*(int(v) for v in text.split(":")))
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"{text!r}: expected MASS:PROP:PRO2, e.g. 300:75:45")
    if setting.mass < 0 or setting.prop <= 0 or setting.pro2 <= 0:
        raise argparse.ArgumentTypeError(f"{text!r}: MASS must be 0 or more, PROP and PRO2 more than 0")
    return setting


def analyse_move(
    t_ms: Sequence[float], pos_um: Sequence[float], target_um: float, band_um: float = SETTLE_BAND_UM
) -> dict:
    """Overshoot, settling time and swings of one move. Settling counts from first reaching the target band to the last
    sample outside it; settle_ms is None when the stage never reached the band or was still outside it at the end."""
    direction = 1 if target_um > pos_um[0] else -1
    error = [(p - target_um) * direction for p in pos_um]  # > 0: past the target
    tail = [p for t, p in zip(t_ms, pos_um) if t >= t_ms[-1] - TAIL_MS]
    result = {"overshoot_um": 0.0, "settle_ms": None, "swings": 0, "tail_pp_um": round(max(tail) - min(tail), 1)}
    first = next((i for i, e in enumerate(error) if e >= -band_um), None)
    if first is None:
        return result
    result["overshoot_um"] = round(max(0.0, max(error[first:])), 1)
    outside = [i for i in range(first, len(error)) if abs(error[i]) > band_um]
    sides = [error[i] > 0 for i in outside]
    result["swings"] = sum(a != b for a, b in zip(sides, sides[1:]))
    if not outside:
        result["settle_ms"] = 0
    elif outside[-1] < len(error) - 1:
        result["settle_ms"] = round(t_ms[outside[-1] + 1] - t_ms[first])
    return result


def summarise(moves: List[dict]) -> dict:
    """The worst of each figure over the moves; settle_ms is None when any move did not settle."""
    settle = [m["settle_ms"] for m in moves]
    return {
        "settle_ms": None if None in settle else max(settle),
        **{k: max(m[k] for m in moves) for k in ("overshoot_um", "swings", "tail_pp_um")},
    }


def elapsed_ms(ticks: Sequence[int]) -> List[float]:
    """The controller's TIME values (0.1 ms, 16 bit, wrapping) as ms from the first."""
    t = [0.0]
    for a, b in zip(ticks, ticks[1:]):
        t.append(t[-1] + ((b - a) % 65536) / 10)
    return t


class SwitcherTuner:
    def __init__(self, axis, um_per_count: float):
        self.axis = axis
        self.um_per_count = um_per_count

    def stop(self):
        self.axis.sendCommand("STOP=0")

    def faults(self) -> List[str]:
        status = int(self.axis.getData("STAT"))
        return [name for bit, name in FAULT_BITS.items() if status >> bit & 1]

    def apply(self, setting: Setting):
        for tag, value in zip(("MASS", "PROP", "PRO2"), setting):
            self.axis.setSetting(tag, value, fromSettingsFile=True)  # as the settings file does: MASS is sent as CFRQ
            time.sleep(0.03)

    def find_index(self):
        self.axis.setSetting("ISPD", "10000")  # um/s
        self.axis.sendCommand("INDX=0")
        time.sleep(0.5)
        deadline = time.monotonic() + INDEX_TIMEOUT_S
        while not self.axis.isEncoderValid():
            if self.faults() or time.monotonic() > deadline:
                raise RuntimeError(f"index not found (faults: {self.faults() or 'none'})")
            time.sleep(0.1)

    def move(self, target_mm: float, speed_mm_s: float, settle_s: float = 0.8) -> dict:
        start_um = int(self.axis.getData("EPOS")) * self.um_per_count
        self.axis.setSetting("SSPD", str(int(speed_mm_s * 1000)))
        time.sleep(0.05)
        self.axis.startLogging()
        self.axis.sendCommand(f"DPOS={round(target_mm * 1000 / self.um_per_count)}")
        time.sleep(abs(target_mm * 1000 - start_um) / 1000 / speed_mm_s + settle_s)
        logs = self.axis.endLogging()
        n = min(len(logs["EPOS"]), len(logs["TIME"]))
        positions = [count * self.um_per_count for count in logs["EPOS"][:n]]
        return {"target_mm": target_mm, **analyse_move(elapsed_ms(logs["TIME"][:n]), positions, target_mm * 1000)}

    def run(self, settings: Sequence[Setting], travel_mm: float, speed_mm_s: float) -> List[dict]:
        results = []
        try:
            self.apply(settings[0])
            self.find_index()
            self.move(-travel_mm, GENTLE_SPEED_MM_S)
            for setting in settings:
                self.apply(setting)
                moves = [self.move(mm, speed_mm_s) for mm in (-travel_mm + 1, -travel_mm, travel_mm, -travel_mm)]
                row = {"setting": str(setting), **summarise(moves), "faults": self.faults(), "moves": moves}
                results.append(row)
                print(format_row(row), flush=True)
                if row["faults"]:
                    print("Fault: stopping here.")
                    break
                if row["settle_ms"] is None:  # still moving: stop it, and go back with the gentlest setting
                    self.stop()
                    time.sleep(0.3)
                    self.apply(settings[0])
                    self.move(-travel_mm, GENTLE_SPEED_MM_S)
        finally:
            self.apply(settings[0])
            self.stop()
            time.sleep(0.3)  # the commands are sent by the communication thread
        return results


def format_row(row: dict) -> str:
    settle = "NOT SETTLED" if row["settle_ms"] is None else f"{row['settle_ms']} ms"
    return (
        f"{row['setting']:32} overshoot {row['overshoot_um']:7.1f} um   settling {settle:>11}   "
        f"swings {row['swings']:2}   {', '.join(row['faults'])}"
    )


def find_port(sn: Optional[str]) -> str:
    from serial.tools import list_ports

    if sn is None:
        import control._def

        sn = control._def.XERYON_SERIAL_NUMBER
    ports = [p.device for p in list_ports.comports() if p.serial_number == str(sn)]
    if not ports:
        raise SystemExit(f"No Xeryon controller with USB serial number {sn}")
    return ports[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sn", help="USB serial number (default: xeryon_serial_number in the machine ini)")
    parser.add_argument("--settings", nargs="+", type=parse_setting, metavar="MASS:PROP:PRO2", help="gentlest first")
    parser.add_argument("--travel", type=float, default=19.0, help="moves between -TRAVEL and +TRAVEL mm (default 19)")
    parser.add_argument("--speed", type=float, default=80.0, help="mm/s (default 80, as XERYON_SPEED)")
    parser.add_argument("--max-time", type=float, default=180.0, help="stop the stage and quit after this many seconds")
    parser.add_argument("--output", help="write every move's figures to this JSON file")
    args = parser.parse_args()
    if not 1 < args.travel <= 19 or args.speed <= 0:
        parser.error("--travel must be over 1 and up to 19, --speed more than 0")
    settings = args.settings or [parse_setting(s) for s in DEFAULT_SETTINGS]

    os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # Xeryon.py reads control/Xeryon_settings.txt
    port = find_port(args.sn)
    print(f"The switcher on {port} will move over +/-{args.travel:g} mm at up to {args.speed:g} mm/s.")
    if input("Is its full travel clear? Type yes to start: ").strip().lower() != "yes":
        raise SystemExit("Not started.")

    import control.Xeryon as xeryon

    xeryon.OUTPUT_TO_CONSOLE = False
    controller = xeryon.Xeryon(port, 115200)
    axis = controller.addAxis(xeryon.Stage.XLA_1250_3N, "Z")  # as ObjectiveChanger2PosController
    controller.start()
    tuner = SwitcherTuner(axis, um_per_count=axis.stage.encoderResolution / 1000)

    def out_of_time():
        print("Out of time: stopping the stage.", flush=True)
        tuner.stop()
        time.sleep(0.3)
        os._exit(1)

    watchdog = threading.Timer(args.max_time, out_of_time)
    watchdog.daemon = True
    watchdog.start()
    try:
        results = tuner.run(settings, args.travel, args.speed)
    finally:
        watchdog.cancel()
        controller.getCommunication().closeCommunication()
    if args.output:
        with open(args.output, "w") as f:
            json.dump(results, f, indent=1)
    print("Done; the stage is stopped. Put the chosen values in control/Xeryon_settings.txt.")


if __name__ == "__main__":
    main()
