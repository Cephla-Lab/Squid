from typing import Optional

import control._def
from control.microcontroller import Microcontroller


def settle_time_s(*, light_on_delay_ms: float) -> float:
    """How long to wait after a piezo move before the light may come on, in seconds.

    The piezo owes MULTIPOINT_PIEZO_DELAY_MS to the sample after every move, in every trigger mode. The
    trigger path may already provide part of it: when the controller strobes a hardware-triggered exposure the
    light comes on strobe-delay after the trigger edge (a rolling shutter's readout; nothing, or only the camera's
    trigger latency, under global reset); every other next light comes on at once (nothing). Only the remainder
    is waited here, so a long-readout rolling camera waits nothing and global reset waits the whole delay.
    """
    return max(0.0, control._def.MULTIPOINT_PIEZO_DELAY_MS - light_on_delay_ms) / 1000.0


class PiezoStage:
    def __init__(self, microcontroller: Microcontroller, config: dict):
        self._mc = microcontroller
        self._config = config
        self._current_position_um = 0
        self._home_position_um = config.get("OBJECTIVE_PIEZO_HOME_UM", 20)
        self._range_um = config.get("OBJECTIVE_PIEZO_RANGE_UM", 300)
        self._control_voltage_range = config.get("OBJECTIVE_PIEZO_CONTROL_VOLTAGE_RANGE", 5)
        self._flip_direction = config.get("OBJECTIVE_PIEZO_FLIP_DIR", False)

    def move_to(self, position_um: float) -> None:
        """Move piezo to absolute position in micrometers"""
        if not 0 <= position_um <= self._range_um:
            raise ValueError(f"Position {position_um}um outside valid range 0-{self._range_um}um")
        self._mc.set_piezo_um(position_um)
        self._current_position_um = position_um

    def move_relative(self, delta_um: float) -> None:
        """Move piezo by relative amount in micrometers"""
        new_pos = self._current_position_um + delta_um
        self.move_to(new_pos)

    def adopt_position(self, position_um: float) -> None:
        """The piezo is already at position_um (the controller reported it at a warm start): track it, moving nothing."""
        self._current_position_um = position_um

    def home(self) -> None:
        """Move piezo to home position"""
        self.move_to(self._home_position_um)

    @property
    def position(self) -> float:
        """Current position in micrometers"""
        return self._current_position_um

    @property
    def range_um(self) -> float:
        """Maximum range in micrometers"""
        return self._range_um
