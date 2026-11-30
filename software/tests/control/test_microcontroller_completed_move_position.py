"""A command that is reported complete is seen together with what the same packet says about the stage.

The read thread clears the in-progress flag when a packet reports the command complete. A caller that waits
for a move and then asks for the position must get the position from that packet, not from the one before it.
"""

import threading

from control.firmware_sim_serial import FirmwareSimSerial
from control.microcontroller import Microcontroller


def test_a_caller_that_waits_for_a_move_reads_the_position_of_the_packet_that_ended_it(monkeypatch):
    mcu = Microcontroller(serial_device=FirmwareSimSerial(strict=True), reset_and_initialize=False)
    in_the_gap = threading.Event()
    go_on = threading.Event()
    real_debug = mcu.log.debug

    def debug(message, *args, **kwargs):
        # The read thread writes this line right after it clears the in-progress flag. Hold it there: a log
        # write lets other threads run, and on a busy machine they run for a while. No timeout: the thread
        # must not go on before the caller has read the position, however slow the machine is. The `finally`
        # below always releases it.
        if "complete" in str(message):
            in_the_gap.set()
            go_on.wait()
        real_debug(message, *args, **kwargs)

    monkeypatch.setattr(mcu.log, "debug", debug)
    try:
        mcu.move_z_to_usteps(1234)
        assert in_the_gap.wait(5)

        mcu.wait_till_operation_is_completed()  # returns at once: the command is no longer in progress
        z_seen = mcu.get_pos()[2]
    finally:
        go_on.set()
        mcu.close()

    assert z_seen == 1234
