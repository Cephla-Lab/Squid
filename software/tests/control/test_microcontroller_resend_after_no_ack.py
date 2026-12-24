"""A command is resent when the controller has not acknowledged it for LAST_COMMAND_ACK_TIMEOUT - and only then.

The read loop decides that without the command lock, and send_command() sets a command's id before the write and
its send time after it. A command sent from another thread under one that is still running (the heartbeat under a
hardware sequence or a long move) must not look unacknowledged in between.
"""

import threading
import time

from control._def import CMD_EXECUTION_STATUS, CMD_SET
from control.microcontroller import Microcontroller, SimSerial

from tests.control.test_microcontroller_sequencer import RecordingSerial
from tests.control.test_sequencer_simulation import _wait_until

ACK_TIMEOUT_S = 0.05


class _HeldSerial(RecordingSerial):
    """RecordingSerial whose write of one command type can be held half way (the command id is set by then, the
    bytes are not out yet), and which can drop a command's answer or send a status packet of its own."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.hold = None  # a command code: its write waits for release
        self.writing = threading.Event()
        self.release = threading.Event()
        self.unanswered = 0  # this many writes get no answer (commands lost on the way)

    def write(self, data, reconnect_tries: int = 0) -> int:
        if data[1] == self.hold:
            self.writing.set()
            assert self.release.wait(5), "the test never released the held write"
        if self.unanswered:
            self.unanswered -= 1
            with self._lock:
                self.commands.append(bytes(data))
            return len(data)
        return super().write(data, reconnect_tries)

    def broadcast(self, cmd_id: int, status) -> None:
        """A status packet the controller sends on its own: the last command it read, and its status."""
        with self._lock:
            self._buffer.extend(
                SimSerial.response_bytes_for(
                    cmd_id, status, 0, 0, 0, 0, False, False, firmware_version=self.firmware_version, flags=self.flags
                )
            )


def _mcu(serial, monkeypatch) -> Microcontroller:
    monkeypatch.setattr(Microcontroller, "LAST_COMMAND_ACK_TIMEOUT", ACK_TIMEOUT_S)
    return Microcontroller(serial, reset_and_initialize=False)


def test_a_command_being_sent_under_a_running_one_is_not_resent_as_timed_out(monkeypatch):
    serial = _HeldSerial()
    mcu = _mcu(serial, monkeypatch)
    try:
        serial.status = CMD_EXECUTION_STATUS.IN_PROGRESS
        run = bytearray(mcu.tx_buffer_length)
        run[1] = CMD_SET.SEQ_RUN
        mcu.send_command(run)  # runs for seconds: in progress, acknowledged
        _wait_until(lambda: serial.bytes_available() == 0, "the run's acknowledgement to be read")
        running_id = serial.commands[-1][0]
        time.sleep(2 * ACK_TIMEOUT_S)  # the running command's send time is now older than the ack timeout

        serial.hold = CMD_SET.HEARTBEAT
        serial.status = CMD_EXECUTION_STATUS.COMPLETED_WITHOUT_ERRORS
        heartbeat = threading.Thread(target=mcu.send_heartbeat)
        heartbeat.start()
        assert serial.writing.wait(2)  # the heartbeat has its id and holds the command lock; nothing is written yet
        serial.broadcast(running_id, CMD_EXECUTION_STATUS.IN_PROGRESS)  # the controller's 10 ms packet meanwhile
        _wait_until(lambda: serial.bytes_available() == 0, "the controller's packet to be read")
        time.sleep(0.05)  # the read loop has judged that packet
        serial.release.set()
        heartbeat.join(2)
        _wait_until(lambda: not mcu.is_busy(), "the heartbeat's own answer")
        time.sleep(0.05)

        assert len(serial.commands_of_type(CMD_SET.HEARTBEAT)) == 1
    finally:
        serial.release.set()
        mcu.close()


def test_a_command_the_controller_never_acknowledged_is_still_resent(monkeypatch):
    serial = _HeldSerial()
    mcu = _mcu(serial, monkeypatch)
    try:
        mcu.send_heartbeat()
        mcu.wait_till_operation_is_completed()
        acknowledged_id = serial.commands[-1][0]

        serial.unanswered = 1  # lost on the way: the controller keeps reporting the command before it
        mcu.turn_off_illumination()
        time.sleep(2 * ACK_TIMEOUT_S)
        serial.broadcast(acknowledged_id, CMD_EXECUTION_STATUS.COMPLETED_WITHOUT_ERRORS)
        mcu.wait_till_operation_is_completed()

        sent = serial.commands_of_type(CMD_SET.TURN_OFF_ILLUMINATION)
        assert len(sent) == 2 and sent[0] == sent[1]
    finally:
        mcu.close()
