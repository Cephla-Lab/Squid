import logging
import threading
import time

import pytest
import control._def
import control.microcontroller
from control.microcontroller import Microcontroller


def get_test_micro() -> control.microcontroller.Microcontroller:
    return control.microcontroller.Microcontroller(
        serial_device=control.microcontroller.get_microcontroller_serial_device(simulated=True)
    )


def assert_pos_almost_equal(expected, actual):
    assert len(actual) == len(expected)
    for e, a in zip(expected, actual):
        assert a == pytest.approx(e)


def test_create_simulated_microcontroller():
    micro = get_test_micro()


def test_microcontroller_simulated_positions():
    micro = get_test_micro()

    micro.move_x_to_usteps(1000)
    micro.wait_till_operation_is_completed()
    micro.move_y_to_usteps(2000)
    micro.wait_till_operation_is_completed()
    micro.move_z_to_usteps(3000)
    micro.wait_till_operation_is_completed()
    micro.move_theta_usteps(4000)
    micro.wait_till_operation_is_completed()

    assert_pos_almost_equal((1000, 2000, 3000, 4000), micro.get_pos())

    micro.home_x()
    micro.wait_till_operation_is_completed()
    assert_pos_almost_equal((0, 2000, 3000, 4000), micro.get_pos())

    micro.home_y()
    micro.wait_till_operation_is_completed()
    assert_pos_almost_equal((0, 0, 3000, 4000), micro.get_pos())

    micro.home_z()
    micro.wait_till_operation_is_completed()
    assert_pos_almost_equal((0, 0, 0, 4000), micro.get_pos())

    micro.home_theta()
    micro.wait_till_operation_is_completed()
    assert_pos_almost_equal((0, 0, 0, 0), micro.get_pos())

    micro.move_x_to_usteps(1000)
    micro.wait_till_operation_is_completed()
    micro.move_y_to_usteps(2000)
    micro.wait_till_operation_is_completed()
    micro.move_z_to_usteps(3000)
    micro.wait_till_operation_is_completed()
    micro.move_theta_usteps(4000)
    micro.wait_till_operation_is_completed()
    assert_pos_almost_equal((1000, 2000, 3000, 4000), micro.get_pos())

    micro.move_x_usteps(1)
    micro.wait_till_operation_is_completed()
    micro.move_y_usteps(2)
    micro.wait_till_operation_is_completed()
    micro.move_z_usteps(3)
    micro.wait_till_operation_is_completed()
    micro.move_theta_usteps(4)
    micro.wait_till_operation_is_completed()
    assert_pos_almost_equal((1001, 2002, 3003, 4004), micro.get_pos())

    micro.zero_x()
    micro.wait_till_operation_is_completed()
    assert_pos_almost_equal((0, 2002, 3003, 4004), micro.get_pos())

    micro.zero_y()
    micro.wait_till_operation_is_completed()
    assert_pos_almost_equal((0, 0, 3003, 4004), micro.get_pos())

    micro.zero_z()
    micro.wait_till_operation_is_completed()
    assert_pos_almost_equal((0, 0, 0, 4004), micro.get_pos())

    micro.zero_theta()
    micro.wait_till_operation_is_completed()
    assert_pos_almost_equal((0, 0, 0, 0), micro.get_pos())

    micro.move_x_to_usteps(1000)
    micro.wait_till_operation_is_completed()
    micro.move_y_to_usteps(2000)
    micro.wait_till_operation_is_completed()
    micro.move_z_to_usteps(3000)
    micro.wait_till_operation_is_completed()
    # There's no move_theta_to_usteps.
    assert_pos_almost_equal((1000, 2000, 3000, 0), micro.get_pos())

    micro.home_xy()
    micro.wait_till_operation_is_completed()
    assert_pos_almost_equal((0, 0, 3000, 0), micro.get_pos())
    micro.close()


@pytest.mark.skip(
    reason="This is likely a bug, but I'm not sure yet.  Tracking in https://linear.app/cephla/issue/S-115/microcontroller-relative-and-absolute-position-sign-mismatch"
)
def test_microcontroller_absolute_and_relative_match():
    micro = get_test_micro()

    def wait():
        micro.wait_till_operation_is_completed()

    micro.home_x()
    wait()

    micro.home_y()
    wait()

    micro.home_z()
    wait()

    micro.home_theta()
    wait()

    # For all our axes, we'd expect that moving to an absolute position from zero brings us to that position.
    # Then doing a relative move of the negative of the absolute position should bring us back to zero.
    abs_position = 1234

    # X
    micro.move_x_to_usteps(abs_position)
    wait()
    assert_pos_almost_equal((abs_position, 0, 0, 0), micro.get_pos())

    micro.move_x_usteps(-abs_position)
    wait()
    assert_pos_almost_equal((0, 0, 0, 0), micro.get_pos())

    # Y
    micro.move_y_to_usteps(abs_position)
    wait()
    assert_pos_almost_equal((0, abs_position, 0, 0), micro.get_pos())

    micro.move_y_usteps(-abs_position)
    wait()
    assert_pos_almost_equal((0, 0, 0, 0), micro.get_pos())

    # Z
    micro.move_z_to_usteps(abs_position)
    wait()
    assert_pos_almost_equal((0, 0, abs_position, 0), micro.get_pos())

    micro.move_z_usteps(-abs_position)
    wait()
    assert_pos_almost_equal((0, 0, 0, 0), micro.get_pos())
    micro.close()


def test_microcontroller_reconnects_serial():
    micro = get_test_micro()
    serial = micro._serial

    def wait():
        micro.wait_till_operation_is_completed()

    some_pos = 1234
    micro.move_x_to_usteps(some_pos)
    wait()
    assert_pos_almost_equal((some_pos, 0, 0, 0), micro.get_pos())

    # Force closed, then make sure the microcontroller handles reconnecting.  Both in the write and read cases
    # For the read, sleep a bit first since we know we have a reader loop spinning that could blowup if reconnects
    # don't work properly.
    serial.close()

    time.sleep(1)
    micro.move_y_to_usteps(2 * some_pos)
    wait()
    assert_pos_almost_equal((some_pos, 2 * some_pos, 0, 0), micro.get_pos())

    serial.close()
    micro.move_z_usteps(3 * some_pos)
    wait()
    assert_pos_almost_equal((some_pos, 2 * some_pos, 3 * some_pos, 0), micro.get_pos())
    micro.close()


def test_home_directions():
    test_micro = get_test_micro()

    dirs = (
        control.microcontroller.HomingDirection.HOMING_DIRECTION_FORWARD,
        control.microcontroller.HomingDirection.HOMING_DIRECTION_BACKWARD,
    )

    home_methods = (test_micro.home_x, test_micro.home_y, test_micro.home_z, test_micro.home_w, test_micro.home_theta)

    def wait():
        test_micro.wait_till_operation_is_completed()

    for d in dirs:
        for hm in home_methods:
            hm(homing_direction=d)
            wait()
            assert test_micro.last_command[3] == d.value

    test_micro.close()


def test_payload_helpers():
    assert isinstance(Microcontroller._int_to_payload(10, 1), int)
    assert isinstance(Microcontroller._int_to_payload(1.1, 2), int)
    assert Microcontroller._int_to_payload(1.1, 2) == 1
    assert Microcontroller._int_to_payload(2**16 - 1, 2) == 2**16 - 1
    assert Microcontroller._int_to_payload(2**16, 2) == 2**16

    assert Microcontroller._payload_to_int([0x00, 0x00, 0x00, 0xFF, 0xFF], 5) == 2**16 - 1
    assert Microcontroller._payload_to_int([0xFF, 0xFF], 2) == -1


def test_set_trigger_mode():
    """Test set_trigger_mode sends correct command to firmware."""
    micro = get_test_micro()

    # Test EDGE mode (0)
    micro.set_trigger_mode(0)
    assert micro.last_command[1] == control._def.CMD_SET.SET_TRIGGER_MODE
    assert micro.last_command[2] == 0

    # Test LEVEL mode (1)
    micro.set_trigger_mode(1)
    assert micro.last_command[1] == control._def.CMD_SET.SET_TRIGGER_MODE
    assert micro.last_command[2] == 1

    # Test with HardwareTriggerMode enum values
    from control._def import HardwareTriggerMode

    micro.set_trigger_mode(HardwareTriggerMode.EDGE)
    assert micro.last_command[2] == 0

    micro.set_trigger_mode(HardwareTriggerMode.LEVEL)
    assert micro.last_command[2] == 1

    micro.close()


def test_abort_current_command_recoverable_logs_at_warning(caplog):
    """recoverable=True → WARNING (caller will retry); default → ERROR (operator attention)."""
    micro = get_test_micro()
    try:
        micro.turn_off_all_ports()
        micro.wait_till_operation_is_completed()
        caplog.clear()

        with caplog.at_level(logging.WARNING, logger="squid.Microcontroller"):
            micro.abort_current_command(reason="test recoverable", recoverable=True)
            recoverable_records = [r for r in caplog.records if "test recoverable" in r.message]
            assert recoverable_records, "expected a log record for the recoverable abort"
            assert all(r.levelno == logging.WARNING for r in recoverable_records)

        caplog.clear()
        micro.acknowledge_aborted_command()
        with caplog.at_level(logging.WARNING, logger="squid.Microcontroller"):
            micro.abort_current_command(reason="test fatal")
            fatal_records = [r for r in caplog.records if "test fatal" in r.message]
            assert fatal_records, "expected a log record for the default abort"
            assert all(r.levelno == logging.ERROR for r in fatal_records)
    finally:
        micro.close()


def test_mcu_state_names_a_command_the_firmware_reports_as_still_in_progress():
    """A firmware that never finishes a move keeps answering IN_PROGRESS for the current command id,
    which matches none of the read loop's recovery branches; the timeout text must say so."""
    micro = get_test_micro()
    try:
        micro.move_z_to_usteps(100)
        micro.wait_till_operation_is_completed()
        # The simulator always completes commands, so stage the stuck-firmware state by hand.
        micro._cmd_id_mcu = micro._cmd_id
        micro._cmd_execution_status = control._def.CMD_EXECUTION_STATUS.IN_PROGRESS
        micro._last_successful_read_time = time.time()

        state = micro._mcu_state()

        assert f"Sent cmd {micro._cmd_id} (MOVETO_Z)" in state
        assert f"mcu reports cmd {micro._cmd_id} status=IN_PROGRESS" in state
        assert "Home the stage to clear it" in state
        assert "gone quiet" not in state
    finally:
        micro.close()


def test_mcu_state_reports_a_quiet_link_instead_of_a_stuck_command():
    micro = get_test_micro()
    try:
        micro.move_z_to_usteps(100)
        micro.wait_till_operation_is_completed()
        micro._cmd_id_mcu = micro._cmd_id
        micro._cmd_execution_status = control._def.CMD_EXECUTION_STATUS.IN_PROGRESS
        micro._last_successful_read_time = time.time() - 5.0

        state = micro._mcu_state()

        assert "5.0 [s] since a valid packet" in state
        assert "gone quiet - check the serial connection" in state
        assert "Home the stage" not in state
    finally:
        micro.close()


def test_wait_timeout_error_includes_mcu_state():
    micro = get_test_micro()
    try:
        micro.move_z_to_usteps(100)
        micro.wait_till_operation_is_completed()
        micro.is_busy = lambda: True  # pin the wait in the busy state so it has to time out

        with pytest.raises(TimeoutError, match=r"timed out after 0.05 \[s\].*Sent cmd \d+ \(MOVETO_Z\)"):
            micro.wait_till_operation_is_completed(0.05)
    finally:
        micro.close()


def _pause_whole_process(duration_s):
    """Stop every thread of this process for duration_s, as a long garbage collection does: the calling thread
    keeps the interpreter to itself for that long."""
    import sys

    switch_interval = sys.getswitchinterval()
    sys.setswitchinterval(60)  # no other thread is given the interpreter until this one gives it up
    try:
        end = time.monotonic() + duration_s
        while time.monotonic() < end:
            pass
    finally:
        sys.setswitchinterval(switch_interval)


def test_wait_survives_a_pause_of_the_whole_process():
    """On 2026-12-18 an 8-day acquisition was aborted by "Current mcu operation timed out after 3 [s] ... The mcu
    has gone quiet", although the stage had finished its move. A garbage collection had stopped every thread of
    the process for 4.2 s: the wait's time ran out meanwhile, and the wait woke before the reader thread had read
    the packet that said the move was done. A wait that wakes late now gives the reader time to catch up."""
    micro = get_test_micro()
    try:
        serial = micro._serial
        serial.hold_in_progress = True  # the move is still under way when the pause starts
        micro.move_x_to_usteps(1000)
        timeout_s = 0.2

        def pause_then_report_the_move_done():
            time.sleep(0.05)  # the wait below has started
            _pause_whole_process(timeout_s + 0.3)  # outlasts the wait
            time.sleep(0.03)  # the controller's next status packet arrives just after the pause
            serial.hold_in_progress = False
            serial.send_status_packet()

        pauser = threading.Thread(target=pause_then_report_the_move_done, daemon=True)
        pauser.start()

        micro.wait_till_operation_is_completed(timeout_s)

        assert not micro.is_busy()
        pauser.join()
    finally:
        micro.close()


def _hold_up_reader(micro):
    """Stop micro's reader thread from reading the serial port until the returned event is set, so that what the
    simulated controller sends stays unread, as it does while this process is paused or badly behind."""
    serial = micro._serial
    reader_may_read = threading.Event()
    real_read = serial.read

    def held_up_read(*args, **kwargs):
        reader_may_read.wait()
        return real_read(*args, **kwargs)

    serial.read = held_up_read
    return reader_may_read


def test_wait_does_not_time_out_while_the_packet_that_ends_it_sits_unread(caplog):
    """The same pause as above with the other outcome of the race: the wait runs out on time, but the reader
    thread is behind and the packet that says the move is done is among those it has not read yet."""
    micro = get_test_micro()
    reader_may_read = _hold_up_reader(micro)
    try:
        micro.move_x_to_usteps(1000)  # the simulator answers "done" at once, in a packet the reader cannot get to
        micro._serial.send_status_packet()  # ... and, like the controller every 10 ms, sends the next one behind it
        threading.Timer(0.3, reader_may_read.set).start()

        with caplog.at_level(logging.WARNING):
            micro.wait_till_operation_is_completed(0.1)

        assert not micro.is_busy()
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("fell behind" in w and "MOVETO_X" in w for w in warnings), warnings
    finally:
        reader_may_read.set()
        micro.close()


def test_one_unread_packet_is_not_this_process_falling_behind():
    """A packet arrives every 10 ms, so one is often waiting when a wait runs out: that is the reader working
    normally. Two or more waiting means it is behind."""
    micro = get_test_micro()
    reader_may_read = _hold_up_reader(micro)
    try:
        micro._serial.send_status_packet()
        assert micro._host_stall_evidence(woke_late_s=0.0) is None

        micro._serial.send_status_packet()
        assert "unread" in micro._host_stall_evidence(woke_late_s=0.0)
    finally:
        reader_may_read.set()
        micro.close()


def test_a_quiet_controller_is_not_this_process_falling_behind():
    """Nothing unread and a wait that woke on time: the controller really is not answering (a pulled cable; the
    simulator sends nothing unprompted either), so the timeout stands and is raised without waiting any longer."""
    micro = get_test_micro()
    try:
        micro._serial.drop_responses = True
        micro.move_x_to_usteps(1000)

        assert micro._host_stall_evidence(woke_late_s=0.0) is None
        assert "late" in micro._host_stall_evidence(woke_late_s=1.2)
        with pytest.raises(TimeoutError, match=r"timed out after 0.15 \[s\]"):
            micro.wait_till_operation_is_completed(0.15)
    finally:
        micro.close()


@pytest.mark.parametrize("answer", [None, OSError("the port is gone")])
def test_a_port_that_cannot_say_what_is_unread_still_times_out(answer):
    """A port that is no longer connected may answer None, or raise, when asked how much is waiting unread
    (AbstractCephlaMicroSerial.bytes_available). Neither is a sign of a backlog: the wait raises its TimeoutError,
    which callers catch, and nothing else."""
    micro = get_test_micro()
    try:
        serial = micro._serial
        serial.drop_responses = True
        micro.move_x_to_usteps(1000)
        real_bytes_available = serial.bytes_available
        this_thread = threading.get_ident()

        def bytes_available():  # the reader thread keeps its working port
            if threading.get_ident() != this_thread:
                return real_bytes_available()
            if isinstance(answer, Exception):
                raise answer
            return answer

        serial.bytes_available = bytes_available

        assert micro._host_stall_evidence(woke_late_s=0.0) is None
        with pytest.raises(TimeoutError, match=r"timed out after 0.15 \[s\]"):
            micro.wait_till_operation_is_completed(0.15)
    finally:
        micro.close()


def test_a_move_the_controller_never_finishes_still_times_out():
    """Catching up on unread packets must not turn a stuck move into a finished one: here the controller keeps
    sending packets, and every one of them says the move is still in progress."""
    micro = get_test_micro()
    stop_sending = threading.Event()
    try:
        serial = micro._serial
        serial.hold_in_progress = True
        micro.move_x_to_usteps(1000)

        def send_status_packets():
            while not stop_sending.wait(0.01):
                serial.send_status_packet()

        threading.Thread(target=send_status_packets, daemon=True).start()

        with pytest.raises(TimeoutError, match="reports this command as in progress"):
            micro.wait_till_operation_is_completed(0.2)
        assert micro.is_busy()
    finally:
        stop_sending.set()
        micro.close()


def test_set_completion_window_encoding():
    """SET_COMPLETION_WINDOW (49, firmware >= 1.6): axis in byte 2, the window in 0.1 um big-endian in bytes 3-4.
    For a wheel one "mm" is one revolution, so 5 degrees is 139 x 1e-4 rev."""
    micro = get_test_micro()
    micro.set_completion_window(control._def.AXIS.W, 5.0 / 360.0)
    assert micro.last_command[1] == control._def.CMD_SET.SET_COMPLETION_WINDOW == 49
    assert micro.last_command[2] == control._def.AXIS.W
    assert (micro.last_command[3] << 8) + micro.last_command[4] == 139
    micro.set_completion_window(control._def.AXIS.W2, 0.0)
    assert micro.last_command[2] == control._def.AXIS.W2
    assert (micro.last_command[3] << 8) + micro.last_command[4] == 0
    for bad in (-0.001, 6.6):
        with pytest.raises(ValueError):
            micro.set_completion_window(control._def.AXIS.W, bad)


def test_set_encoder_reporting_and_ramp_profile_encoding():
    """SET_ENCODER_REPORTING (44) and SET_RAMP_PROFILE (47), firmware >= 1.6: axis in byte 2, mode in byte 3."""
    micro = get_test_micro()
    try:
        micro.set_encoder_reporting(control._def.AXIS.W)
        assert micro.last_command[1] == control._def.CMD_SET.SET_ENCODER_REPORTING == 44
        assert micro.last_command[2] == control._def.AXIS.W
        assert micro.last_command[3] == control._def.ENCODER_REPORTING.ENC_IN_THETA == 1
        micro.set_encoder_reporting(control._def.AXIS.W, control._def.ENCODER_REPORTING.OFF)
        assert micro.last_command[3] == 0

        micro.set_ramp_profile(control._def.AXIS.W, control._def.RAMP_PROFILE.TRAPEZOID)
        assert micro.last_command[1] == control._def.CMD_SET.SET_RAMP_PROFILE == 47
        assert micro.last_command[2] == control._def.AXIS.W
        assert micro.last_command[3] == 1
        micro.set_ramp_profile(control._def.AXIS.W2, control._def.RAMP_PROFILE.SSHAPE)
        assert (micro.last_command[2], micro.last_command[3]) == (control._def.AXIS.W2, 2)
        with pytest.raises(ValueError):
            micro.set_ramp_profile(control._def.AXIS.W, 3)
        with pytest.raises(ValueError):
            micro.set_encoder_reporting(control._def.AXIS.W, 3)  # validated like its sibling
    finally:
        micro.close()


def _status_packet(theta, byte19, dev):
    from crc import CrcCalculator, Crc8

    msg = bytearray(control.microcontroller.SimSerial.response_bytes_for(0, 0, 0, 0, 0, theta, False, False))
    msg[19] = byte19
    msg[20:22] = int(dev).to_bytes(2, "big", signed=True)
    msg[-1] = CrcCalculator(Crc8.CCITT, table_based=True).calculate_checksum(bytes(msg[:-1]))
    return bytes(msg)


def _wait_for(predicate, timeout_s=2.0):
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_status_packet_with_encoder_reporting_is_decoded():
    """Firmware >= 1.6 with reporting on: theta field = ENC_POS, byte 19 = flags (bit 0 reporting, bits 4-6 the
    axis), bytes 20-21 = int16 ENC_POS - XACTUAL. A packet without the reporting bit clears the flags and
    keeps the last reading."""
    micro = get_test_micro()
    try:
        serial = micro._serial
        flags = (1 << control._def.ENC_FLAG.REPORTING) | (control._def.AXIS.W << control._def.ENC_FLAG.AXIS_SHIFT)
        with serial._update_lock:
            serial.response_buffer.extend(_status_packet(-12345, flags, -7))
            serial._in_waiting = len(serial.response_buffer)
        assert _wait_for(lambda: micro.get_encoder_state()["reporting"])
        assert micro.get_pos()[3] == 0  # the theta field carries the encoder: theta itself is unchanged
        state = micro.get_encoder_state()
        assert state == {
            "reporting": True,
            "pid_enabled": False,
            "axis": control._def.AXIS.W,
            "encoder_pos": -12345,
            "deviation": -7,
        }

        with serial._update_lock:
            serial.response_buffer.extend(_status_packet(0, 0, 0))
            serial._in_waiting = len(serial.response_buffer)
        assert _wait_for(lambda: not micro.get_encoder_state()["reporting"])
        state = micro.get_encoder_state()
        assert (state["encoder_pos"], state["deviation"]) == (-12345, -7)
    finally:
        micro.close()
