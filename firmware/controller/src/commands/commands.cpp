#include "commands.h"
#include "stage_commands.h"           // the readiness gate the move commands use

#include "../limit_switches.h"
#include "../operations.h"                // focus_adopt_z_target()
#include "../utils/focus_wheel.h"
#include "../focus_wheel_power_up.h"
#include "../init.h"                     // report_driver_probe()
#include "../tmc/drivers/driver_probe.h"
#include "../tmc/drivers/stepper_driver.h"
#include "../trigger_pins.h"
#include "sequence_commands.h"

CommandCallback cmd_map[256] = {0};

void init_callbacks()
{
    cmd_map[MOVE_X] = &callback_move_x;
    cmd_map[MOVE_Y] = &callback_move_y;
    cmd_map[MOVE_Z] = &callback_move_z;
    cmd_map[MOVE_W] = &callback_move_w;
    cmd_map[MOVE_W2] = &callback_move_w2;
    cmd_map[MOVETO_X] = &callback_move_to_x;
    cmd_map[MOVETO_Y] = &callback_move_to_y;
    cmd_map[MOVETO_Z] = &callback_move_to_z;
    cmd_map[MOVETO_W] = &callback_move_to_w;
    cmd_map[MOVETO_W2] = &callback_move_to_w2;
    cmd_map[SET_LIM] = &callback_set_lim;
    cmd_map[SET_HOME_SAFETY_MERGIN] = &callback_set_home_safety_margin;
    cmd_map[SET_LIMIT_SWITCH_CONFIG] = &callback_set_limit_switch_config;
    cmd_map[SET_PID_ARGUMENTS] = &callback_set_pid_arguments;
    cmd_map[CONFIGURE_STEPPER_DRIVER] = &callback_configure_stepper_driver;
    cmd_map[SET_MAX_VELOCITY_ACCELERATION] = &callback_set_max_velocity_acceleration;
    cmd_map[SET_LEAD_SCREW_PITCH] = &callback_set_lead_screw_pitch;
    cmd_map[HOME_OR_ZERO] = &callback_home_or_zero;
    cmd_map[SET_OFFSET_VELOCITY] = &callback_set_offset_velocity;
    cmd_map[TURN_ON_ILLUMINATION] = &callback_turn_on_illumination;
    cmd_map[TURN_OFF_ILLUMINATION] = &callback_turn_off_illumination;
    cmd_map[SET_ILLUMINATION] = &callback_set_illumination;
    cmd_map[SET_ILLUMINATION_LED_MATRIX] = &callback_set_illumination_led_matrix;
    // Multi-port illumination commands (firmware v1.0+)
    cmd_map[SET_PORT_INTENSITY] = &callback_set_port_intensity;
    cmd_map[TURN_ON_PORT] = &callback_turn_on_port;
    cmd_map[TURN_OFF_PORT] = &callback_turn_off_port;
    cmd_map[SET_PORT_ILLUMINATION] = &callback_set_port_illumination;
    cmd_map[SET_MULTI_PORT_MASK] = &callback_set_multi_port_mask;
    cmd_map[TURN_OFF_ALL_PORTS] = &callback_turn_off_all_ports;
    cmd_map[SET_WATCHDOG_TIMEOUT] = &callback_set_watchdog_timeout;
    cmd_map[HEARTBEAT] = &callback_heartbeat;
    cmd_map[ACK_JOYSTICK_BUTTON_PRESSED] = &callback_ack_joystick_button_pressed;
    cmd_map[ANALOG_WRITE_ONBOARD_DAC] = &callback_analog_write_onboard_dac;
    cmd_map[SET_DAC80508_REFDIV_GAIN] = &callback_set_dac80508_defdiv_gain;
    cmd_map[SET_ILLUMINATION_INTENSITY_FACTOR] = &callback_set_illumination_intensity_factor;
    cmd_map[SET_STROBE_DELAY] = &callback_set_strobe_delay;
    cmd_map[SEND_HARDWARE_TRIGGER] = &callback_send_hardware_trigger;
    cmd_map[SET_PIN_LEVEL] = &callback_set_pin_level;
    cmd_map[CONFIGURE_STAGE_PID] = &callback_configure_stage_pid;
    cmd_map[ENABLE_STAGE_PID] = &callback_enable_stage_pid;
    cmd_map[DISABLE_STAGE_PID] = &callback_disable_stage_pid;
    cmd_map[INITFILTERWHEEL] = &callback_initfilterwheel;
    cmd_map[INITFILTERWHEEL_W2] = &callback_initfilterwheel_w2;
    cmd_map[SET_AXIS_DISABLE_ENABLE] = &callback_set_axis_disable_enable;
    cmd_map[SET_TRIGGER_MODE] = &callback_set_trigger_mode;

    cmd_map[INITIALIZE] = &callback_initialize;
    cmd_map[SET_ENCODER_REPORTING] = &callback_set_encoder_reporting;
    cmd_map[SET_RAMP_PROFILE] = &callback_set_ramp_profile;
    cmd_map[SET_COMPLETION_WINDOW] = &callback_set_completion_window;
    cmd_map[SET_FOCUS_WHEEL_MODE] = &callback_set_focus_wheel_mode;
    cmd_map[SET_PANEL_LOCK] = &callback_set_panel_lock;
    cmd_map[STORE_CONFIG_SIGNATURE] = &callback_store_config_signature;
    cmd_map[QUERY_STARTUP_STATE] = &callback_query_startup_state;
    cmd_map[RESET] = &callback_reset;
    cmd_map[SEQ_WRITE] = &callback_seq_write;
    cmd_map[SEQ_COMMIT] = &callback_seq_commit;
    cmd_map[SEQ_RUN] = &callback_seq_run;
    cmd_map[SEQ_CANCEL] = &callback_seq_cancel;
}

void callback_default()
{
    // TODO: This is for future use, e.g., when we implement immediate error reporting back to the
    // host. For now, do nothing.
}

void callback_ack_joystick_button_pressed()
{
    joystick_button_pressed = false;
}

void callback_analog_write_onboard_dac()
{
    int dac = buffer_rx[2];
    uint16_t value = ( uint16_t(buffer_rx[3]) * 256 + uint16_t(buffer_rx[4]) );
    set_DAC8050x_output(dac, value);
}

void callback_set_dac80508_defdiv_gain()
{
    uint8_t div   = buffer_rx[2];
    uint8_t gains = buffer_rx[3];
    set_DAC8050x_gain(div, gains);
}

void callback_set_strobe_delay()
{
    if (!controller::trigger_channel_valid(controller::kActive, buffer_rx[2])) {
        mcu_cmd_execution_status = CMD_EXECUTION_ERROR;
        return;
    }
    strobe_delay[buffer_rx[2]] = uint32_t(buffer_rx[3]) << 24 | uint32_t(buffer_rx[4]) << 16 | uint32_t(buffer_rx[5]) << 8 | uint32_t(buffer_rx[6]);
}

void callback_send_hardware_trigger()
{
    int camera_channel = buffer_rx[2] & 0x0f;
    if (!controller::trigger_channel_valid(controller::kActive, camera_channel)) {
        mcu_cmd_execution_status = CMD_EXECUTION_ERROR;
        return;
    }

    // Some (all?) the arrays used by the trigger timer interrupt use data types that don't have
    // atomic writes, so we need to disable interrupts here to make sure the timer interrupt
    // doesn't get partially written values.
    noInterrupts();

    // For level trigger mode, ignore new triggers while one is already active
    if (trigger_mode != 0 && trigger_asserted[camera_channel]) {
        interrupts();
        return;
    }

    control_strobe[camera_channel] = buffer_rx[2] >> 7;
    illumination_on_time[camera_channel] = uint32_t(buffer_rx[3]) << 24 | uint32_t(buffer_rx[4]) << 16 | uint32_t(buffer_rx[5]) << 8 | uint32_t(buffer_rx[6]);
    trigger_assert(camera_channel);
    timestamp_trigger_rising_edge[camera_channel] = micros();
    trigger_asserted[camera_channel] = true;
    interrupts();
}

void callback_set_pin_level()
{
    int pin = buffer_rx[2];
    bool level = buffer_rx[3];
    digitalWrite(pin, level);
}

void callback_configure_stage_pid()
{
    uint8_t axis = protocol_axis_to_internal(buffer_rx[2]);
    if (axis == 0xFF) return;  // Invalid axis

    int flip_direction = buffer_rx[3];
    int transitions_per_revolution = (buffer_rx[4] << 8) + buffer_rx[5];
    // Init encoder. transitions per revolution, velocity filter wait time (# of clock cycles), IIR filter exponent, vmean update frequency, invert direction (must increase as microsteps increases)
    tmc4361A_init_ABN_encoder(&tmc4361[axis], transitions_per_revolution, 32, 4, 512, flip_direction);
    // Init PID. target reach tolerance, position error tolerance, P, I, and D coefficients, max speed, winding limit, derivative update rate
    if (axis == x)
        tmc4361A_init_PID(&tmc4361[axis], 25, 25, axes_pid_arg[axis].p, axes_pid_arg[axis].i, axes_pid_arg[axis].d, tmc4361A_vmmToMicrosteps(&tmc4361[axis], MAX_VELOCITY_X_mm), 32767, 2);
    else if (axis == y)
        tmc4361A_init_PID(&tmc4361[axis], 25, 25, axes_pid_arg[axis].p, axes_pid_arg[axis].i, axes_pid_arg[axis].d, tmc4361A_vmmToMicrosteps(&tmc4361[axis], MAX_VELOCITY_Y_mm), 32767, 2);
    else if (axis == z)
        tmc4361A_init_PID(&tmc4361[axis], 25, 25, axes_pid_arg[axis].p, axes_pid_arg[axis].i, axes_pid_arg[axis].d, tmc4361A_vmmToMicrosteps(&tmc4361[axis], MAX_VELOCITY_Z_mm), 4096, 2);
    else if (axis == w) {
        if (enable_filterwheel == true)
            tmc4361A_init_PID(&tmc4361[axis], 2, 2, axes_pid_arg[axis].p, axes_pid_arg[axis].i, axes_pid_arg[axis].d, tmc4361A_vmmToMicrosteps(&tmc4361[axis], MAX_VELOCITY_W_mm), 4096, 2);
    }
    else if (axis == w2) {
        if (enable_filterwheel_w2 == true)
            tmc4361A_init_PID(&tmc4361[axis], 2, 2, axes_pid_arg[axis].p, axes_pid_arg[axis].i, axes_pid_arg[axis].d, tmc4361A_vmmToMicrosteps(&tmc4361[axis], MAX_VELOCITY_W_mm), 4096, 2);
    }
}

void callback_enable_stage_pid()
{
    uint8_t axis = protocol_axis_to_internal(buffer_rx[2]);
    if (axis == 0xFF) return;  // Invalid axis

    // Closed loop on the filter wheels is not supported: refused like a bad move.
    if (axis == w || axis == w2)
    {
        mcu_cmd_execution_status = CMD_EXECUTION_ERROR;
        return;
    }

    /*
      This is an actuator path, not a configuration write. PID_BPG0 sets
      ENC_IN_CONF.REGULATION_MODUS, which hands the axis to the TMC4361A's
      closed loop: from that write on the controller drives the motor
      continuously to null the encoder error, with no further command from the
      host. On an axis the probe could not identify, the current scaling — and
      therefore the torque — is unknown, so this is gated exactly like a move.

      It reports the rejection rather than dropping it silently: ENABLE_STAGE_PID
      is a host command, so the host is owed an answer. That is the same split
      the rest of the branch makes — host commands report through
      axis_driver_ready, the joystick and focus-wheel paths in operations.cpp
      reject silently because there is no command to attribute a failure to.

      Note this also gates the PID_BPG0 re-enables in finalize_homing_* : they
      fire only when stage_PID_enabled[axis] is set, and this is the only writer
      that sets it.
    */
    if (!axis_driver_ready(axis)) return;

    tmc4361A_set_PID(&tmc4361[axis], PID_BPG0);
    stage_PID_enabled[axis] = 1;
}

// SET_ENCODER_REPORTING (44): [2] protocol axis, [3] ENCODER_REPORT_* mode.
// Chooses which axis's encoder the status packet carries and how; see
// send_position_update(). Reporting is a read-only diagnostic: it moves nothing.
// The encoder must have been set up with CONFIGURE_STAGE_PID (scale and direction;
// that command engages nothing) for the values to be in microsteps.
void callback_set_encoder_reporting()
{
    uint8_t axis = protocol_axis_to_internal(buffer_rx[2]);
    uint8_t mode = buffer_rx[3];
    bool on = axis != 0xFF && mode != ENCODER_REPORT_OFF && mode <= ENCODER_REPORT_ENC_AS_POSITION;

    // Reporting reads the chip every packet; a wheel's chip is only usable after INITFILTERWHEEL.
    // A refused command changes nothing.
    if (on && !axis_driver_ready(axis)) return;
    // The focus wheel count (FOCUS_WHEEL_TO_HOST) uses the same status bytes.
    if (!fw_encoder_reporting_allowed(on, focus_wheel_mode))
    {
        mcu_cmd_execution_status = CMD_EXECUTION_ERROR;
        return;
    }

    encoder_report_axis = on ? axis : 0xFF;
    encoder_report_mode = on ? mode : ENCODER_REPORT_OFF;
    bool as_position = on && mode == ENCODER_REPORT_ENC_AS_POSITION;
    X_use_encoder = as_position && axis == x;
    Y_use_encoder = as_position && axis == y;
    Z_use_encoder = as_position && axis == z;
}

// Switch the wheel's routing. Entering TO_HOST restarts the count; entering DRIVES_Z takes Z's
// target, so the wheel resumes from where Z is headed and do_focus_control() cannot move it (host
// moves keep focusPosition in step already).
static void focus_wheel_enter(uint8_t mode)
{
    if (mode == FOCUS_WHEEL_TO_HOST && focus_wheel_mode != FOCUS_WHEEL_TO_HOST)
        focus_wheel_host_count = 0;
    if (mode == FOCUS_WHEEL_DRIVES_Z && focus_wheel_mode != FOCUS_WHEEL_DRIVES_Z)
        focus_adopt_z_target();
    focus_wheel_mode = mode;
}

// SET_FOCUS_WHEEL_MODE (65): [2] FOCUS_WHEEL_DRIVES_Z or FOCUS_WHEEL_TO_HOST, [3] flags.
// TO_HOST stops the wheel from moving Z and counts its ticks for the status packet
// (bytes 14-17, from 0 when enabled), so the host can drive another focus axis. With
// FOCUS_WHEEL_SAVE_AS_POWER_UP the mode is also stored as the power-up mode (EEPROM, written
// only when it changes), which power-up, RESET and INITIALIZE use. Refused for an unknown mode
// or flag, and for TO_HOST while encoder reporting holds those bytes; nothing changes then.
void callback_set_focus_wheel_mode()
{
    uint8_t mode = buffer_rx[2];
    uint8_t flags = buffer_rx[3];
    if (!fw_mode_allowed(mode, encoder_report_axis != 0xFF) || (flags & ~FOCUS_WHEEL_SAVE_AS_POWER_UP))
    {
        mcu_cmd_execution_status = CMD_EXECUTION_ERROR;
        return;
    }
    if (flags & FOCUS_WHEEL_SAVE_AS_POWER_UP)
    {
        focus_wheel_power_up_mode = mode;
        focus_wheel_power_up_save(mode);
    }
    focus_wheel_enter(mode);
}

// SET_PANEL_LOCK (66): [2] 1 locks the control panel, 0 unlocks it. Locked, an accepted panel packet
// moves nothing (utils/panel_lock.h). Locking also releases the stick now, so a joystick move under way
// stops at the next check_joystick() through its rest-position branch. Refused for any other value.
// Not saved: RESET and INITIALIZE unlock.
void callback_set_panel_lock()
{
    uint8_t lock = buffer_rx[2];
    if (lock > 1)
    {
        mcu_cmd_execution_status = CMD_EXECUTION_ERROR;
        return;
    }
    panel_locked_by_host = lock;
    if (lock)
    {
        joystick_delta_x = 0;
        joystick_delta_y = 0;
        flag_read_joystick = true;
    }
}

// SET_RAMP_PROFILE (47): [2] protocol axis, [3] RAMP_PROFILE_TRAPEZOID (1) or
// RAMP_PROFILE_SSHAPE (2). Rewrites the ramp registers at once. INITFILTERWHEEL and RESET
// return the axis to the S-shape; INITIALIZE does not.
void callback_set_ramp_profile()
{
    uint8_t axis = protocol_axis_to_internal(buffer_rx[2]);
    if (axis == 0xFF) return;
    uint8_t profile = buffer_rx[3];
    if (profile != RAMP_PROFILE_TRAPEZOID && profile != RAMP_PROFILE_SSHAPE) return;
    // The ramp init writes the chip; a wheel's chip is only usable after INITFILTERWHEEL.
    if (!axis_driver_ready(axis)) return;
    tmc4361[axis].ramp_profile = profile;
    tmc4361A_sRampInit(&tmc4361[axis]);
}

// SET_COMPLETION_WINDOW (49): [2] protocol axis, [3..4] window in 0.1 um of travel. While a
// move is inside the window the ramp is still finishing, but the host is told COMPLETED so an
// exposure can start while the last part is travelled. Meant for the filter wheels, where the
// filter's clear aperture covers the field for the last few degrees of a slot change (their
// "mm" is one revolution, so 1e-4 rev = 0.036 deg per unit). 0 (default) = complete only at the
// exact target with the ramp stopped, as before. Homing is not affected, and an axis whose
// closed loop is enabled ignores the window (see within_completion_window()).
void callback_set_completion_window()
{
    uint8_t axis = protocol_axis_to_internal(buffer_rx[2]);
    if (axis == 0xFF) return;
    // Stored as received (0.1 um units), NOT as microsteps: the host changes an axis's microstepping with
    // CONFIGURE_STEPPER_DRIVER whenever it likes, and a window converted here would silently become eight times
    // wider when a wheel goes from 64 to 8 usteps/FS. within_completion_window() converts at the moment it checks.
    completion_window_units[axis] = (uint16_t(buffer_rx[3]) << 8) + uint16_t(buffer_rx[4]);
}

void callback_disable_stage_pid()
{
    uint8_t axis = protocol_axis_to_internal(buffer_rx[2]);
    if (axis == 0xFF) return;  // Invalid axis

    tmc4361A_set_PID(&tmc4361[axis], PID_DISABLE);
    stage_PID_enabled[axis] = 0;
}

// Helper function for filter wheel initialization (shared by W and W2)
static void init_filterwheel_axis(uint8_t axis)
{
    tmc4361A_init(&tmc4361[axis], pin_TMC4361_CS[axis], &tmc4361_configs[axis], tmc4361A_defaultRegisterResetState);
    pinMode(pin_TMC4361_CS[axis], OUTPUT);
    digitalWrite(pin_TMC4361_CS[axis], HIGH);

    // Per-axis driver parameters, re-set on every run: tmc4361A_init() above
    // zeroes r_sense, and a TMC2660 wheel asked for current with r_sense = 0
    // encodes CS = 0, i.e. minimum current.
    tmc4361[axis].r_sense = R_sense_w;
    tmc4361[axis].current_range = CURRENT_RANGE_W;
    tmc4361[axis].current_range_floor = CURRENT_RANGE_W;

    // Probe EVERY time this runs, not only on the first INITFILTERWHEEL.
    // tmc4361A_init() on the first line of this function resets driver_type to
    // DRIVER_UNKNOWN, so a cached boot-time verdict does not survive to here;
    // skipping the probe would leave the wheel at DRIVER_UNKNOWN and rejecting
    // every move. This is also the design's second gate path: it re-probes an
    // already-configured TMC2660 (SDOFF = 1, RDSEL = 2), which cold boot never
    // exercises.
    tmc_driver_probe(&tmc4361[axis]);
    tmc_driver_init(&tmc4361[axis], clk_Hz_TMC4361);
#ifdef TMC_PROBE_REPORT
    // BENCH BUILDS ONLY. ASCII on the status link: the host accepts any 24-byte
    // window ending in a zero byte and reports a garbage stage position as real
    // (see report_driver_probe() in init.cpp). Design section 10 step 0 needs the
    // raw word from THIS path too: it re-probes an already-configured TMC2660 at
    // SDOFF = 1 / RDSEL = 2, where SG and SE are both zero at standstill.
    report_driver_probe(axis);
#endif
    // False means the driver refused the current: unencodable for this part and
    // R_sense, or no identified driver on this axis at all. Either way the wheel
    // is not at the current the globals claim, so the host has to hear about it.
    // Only mcu_cmd_execution_status, never mcu_cmd_execution_in_progress -
    // INITFILTERWHEEL never claims in_progress, and clearing it here would
    // unwind an unrelated motion still running on another axis. Same contract as
    // report_move_error() in stage_commands.cpp.
    if (!tmc4361A_motor_config(&tmc4361[axis], W_MOTOR_RMS_CURRENT_mA, W_MOTOR_I_HOLD, SCREW_PITCH_W_MM, FULLSTEPS_PER_REV_W, MICROSTEPPING_W))
        mcu_cmd_execution_status = CMD_EXECUTION_ERROR;
    tmc4361A_enableLimitSwitch(&tmc4361[axis], lft_sw_pol[axis], LEFT_SW, false);

    // Calculate velocity and acceleration (ensures values are set for both W and W2)
    max_velocity_usteps[axis] = tmc4361A_vmmToMicrosteps(&tmc4361[axis], MAX_VELOCITY_W_mm);
    max_acceleration_usteps[axis] = tmc4361A_ammToMicrosteps(&tmc4361[axis], MAX_ACCELERATION_W_mm);

    tmc4361A_setMaxSpeed(&tmc4361[axis], max_velocity_usteps[axis]);
    tmc4361A_setMaxAcceleration(&tmc4361[axis], max_acceleration_usteps[axis]);
    tmc4361[axis].rampParam[ASTART_IDX] = 0;
    tmc4361[axis].rampParam[DFINAL_IDX] = 0;
    tmc4361A_sRampInit(&tmc4361[axis]);

    tmc4361A_set_PID(&tmc4361[axis], PID_DISABLE);

    tmc4361A_enableHomingLimit(&tmc4361[axis], rht_sw_pol[axis], TMC4361_homing_sw[axis], home_safety_margin[axis]);
    tmc4361A_disableVirtualLimitSwitch(&tmc4361[axis], -1);
    tmc4361A_disableVirtualLimitSwitch(&tmc4361[axis], 1);
}

void callback_initfilterwheel()
{
    enable_filterwheel = true;
    init_filterwheel_axis(w);
}

void callback_initfilterwheel_w2()
{
    enable_filterwheel_w2 = true;
    init_filterwheel_axis(w2);
}

void callback_set_axis_disable_enable()
{
    uint8_t axis = protocol_axis_to_internal(buffer_rx[2]);
    if (axis == 0xFF) return;  // Invalid axis

    int status = buffer_rx[3];
    if (status == 0) {
        tmc_driver_enable(&tmc4361[axis], false);
    }
    else {
        tmc_driver_enable(&tmc4361[axis], true);
    }

    // Startup state (1.9): a disabled stage driver drops that axis's homed flag, and the stage is unhealthy until it
    // is enabled again. Stage axes only, by PROTOCOL number (buffer_rx[2]); `axis` above is the internal index.
    if (buffer_rx[2] == AXIS_X || buffer_rx[2] == AXIS_Y || buffer_rx[2] == AXIS_Z)
        hv_driver_enable(&homing_validity, buffer_rx[2], status != 0);
}

void callback_set_trigger_mode()
{
    if (buffer_rx[2] <= 1)
        trigger_mode = buffer_rx[2];
}

// Firmware 1.9 startup state. Both commands carry [2..5] = the host's configuration signature (big-endian) and
// [6] = (format << 4) | mask. Neither moves anything.
static uint32_t startup_command_signature()
{
    return uint32_t(buffer_rx[2]) << 24 | uint32_t(buffer_rx[3]) << 16 | uint32_t(buffer_rx[4]) << 8 | uint32_t(buffer_rx[5]);
}

// STORE_CONFIG_SIGNATURE (67): keep the signature of the configuration the host has just sent ([6] mask nibble 0).
// A different signature or format, or one stored after a covered setting changed, clears every homed flag.
void callback_store_config_signature()
{
    hv_store_signature(&homing_validity, startup_command_signature(), buffer_rx[6] >> 4);
}

// QUERY_STARTUP_STATE (68): [6] low nibble = the axes that must be homed (bit a = protocol axis a). It reads the
// chips and writes nothing to them. The verdict goes out in the packet's execution-status byte (byte 1), as
// STARTUP_VERDICT_STATUS_BASE (64) + STARTUP_VERDICT_*, until the next command (send_position_update,
// hv_packet_status); the query answers even while a crashed session's command is still IN_PROGRESS.
void callback_query_startup_state()
{
    uint8_t at_rest_mask = 0;
    bool tmc_config_ok = true;
    for (uint8_t a = AXIS_X; a <= AXIS_Z; a++)   // protocol axes; the chips are indexed by internal axis
    {
        TMC4361ATypeDef *tmc = &tmc4361[protocol_axis_to_internal(a)];
        if (tmc4361A_readInt(tmc, TMC4361A_VACTUAL) == 0 && tmc4361A_currentPosition(tmc) == tmc4361A_targetPosition(tmc))
            at_rest_mask |= uint8_t(1 << a);
        bool intact = tmc_config_intact(tmc);
        tmc_config_ok = tmc_config_ok && intact;
    }
    // A drop latched since this loop pass began has not been consumed yet: apply it before answering
    hv_consume_power_drop(&homing_validity, &power_good_drop_latched);
    startup_verdict = hv_verdict(&homing_validity, startup_command_signature(), buffer_rx[6] >> 4, buffer_rx[6] & 0x0F,
                                 at_rest_mask, digitalRead(pin_PG), tmc_config_ok);
    startup_verdict_pending = true;
}

void callback_initialize()
{
    // Startup state (1.9): the TMC4361A soft resets below (tmc_driver_init) put XACTUAL back to 0, so no axis is homed
    // any more, and the signature is emptied until the host configures and stores it again. tmc_driver_init also
    // re-enables every identified driver.
    hv_initialize(&homing_validity);

    // reset z target position so that z does not move when "current position" for z is set to 0
    focusPosition = 0;
    jp_forget_wheel(&joystick_panel);
    // Re-initialise the TMC4361A and its power stage on each stage axis.
    //
    // This path does NOT call tmc4361A_init(), so driver_type still holds the
    // verdict the boot probe cached — and an axis the boot probe could not
    // identify would otherwise stay move-rejecting until someone power-cycles
    // the instrument, since W/W2 are the only axes with a runtime re-probe.
    // INITIALIZE is an explicit re-initialisation command, so it is the right
    // place to give the operator a second look at a dead axis.
    //
    // Only DRIVER_UNKNOWN axes are re-probed. An axis that WAS identified keeps
    // its verdict untouched, which matters for two reasons. It preserves M5 —
    // a probed TMC2660 sees exactly master's SPI traffic on this path, with no
    // probe datagrams inserted ahead of the init. And it keeps the healthy
    // axes away from a read the design has not yet closed: re-probing an
    // already-configured TMC2660 reads it at SDOFF = 1 / RDSEL = 2, where SG
    // and SE are both zero at standstill, and whether that can come back
    // all-zeros is exactly the open question design section 10 step 0 goes to
    // the bench to answer (see TMC4361A.h on driver_probe_raw). If it can, an
    // unconditional re-probe here would let INITIALIZE turn a working stage
    // axis into a rejected one — the opposite of the recovery this is for.
    for (int i = 0; i < STAGE_AXES; i++)
    {
        if (tmc4361[i].driver_type == DRIVER_UNKNOWN)
            tmc_driver_probe(&tmc4361[i]);
        tmc_driver_init(&tmc4361[i], clk_Hz_TMC4361); // set up ICs with SPI control and other parameters
    }

    // Re-apply run current. Master got this for free: tmc4361A_tmc2660_init()
    // ended in tmc4361A_cScaleInit(), which rewrote SGCSCONF from the retained
    // cscaleParam. tmc2240_driver_init() deliberately does the opposite - it
    // seeds IHOLD_IRUN to zero so a 2240 is never energised at an unknown
    // current - and leaves the real value to the caller, so a 2240 axis that
    // was only INITIALIZEd would sit at IRUN = 0 and produce no torque. The
    // host does follow INITIALIZE with cmd 21 today, but that is its ordering,
    // not an invariant of this firmware.
    //
    // On a TMC2660 axis this repeats the cScaleInit the init above just did,
    // from the same struct fields, so the registers land on the same values.
    //
    // All three run before the verdict is read - one dead axis must not stop
    // the other two being re-energised. False means the driver refused the
    // current: unencodable for this part and R_sense, or no identified driver
    // on this axis at all (that one is now reachable here, because the boot
    // probe's failures are exactly what the re-probe above is for). The stage
    // is then not at the current the globals claim, and INITIALIZE has one
    // status for the whole command, so any refusal fails it.
    //
    // Only mcu_cmd_execution_status, never mcu_cmd_execution_in_progress -
    // INITIALIZE never claims in_progress, and clearing it here would unwind an
    // unrelated motion still running on another axis. Same contract as
    // report_move_error() in stage_commands.cpp.
    bool x_current_ok = tmc_driver_set_current(&tmc4361[x], X_MOTOR_RMS_CURRENT_mA, X_MOTOR_I_HOLD);
    bool y_current_ok = tmc_driver_set_current(&tmc4361[y], Y_MOTOR_RMS_CURRENT_mA, Y_MOTOR_I_HOLD);
    bool z_current_ok = tmc_driver_set_current(&tmc4361[z], Z_MOTOR_RMS_CURRENT_mA, Z_MOTOR_I_HOLD);
    if (!(x_current_ok && y_current_ok && z_current_ok))
        mcu_cmd_execution_status = CMD_EXECUTION_ERROR;

    // enable limit switch reading
    limit_switches_program(x, flip_limit_switch_x);
    limit_switches_program(y, flip_limit_switch_y);
    limit_switches_program(z, false);

    // motion profile
    uint32_t max_velocity_usteps[STAGE_AXES];
    uint32_t max_acceleration_usteps[STAGE_AXES];
    max_acceleration_usteps[x] = tmc4361A_ammToMicrosteps(&tmc4361[x], MAX_ACCELERATION_X_mm);
    max_acceleration_usteps[y] = tmc4361A_ammToMicrosteps(&tmc4361[y], MAX_ACCELERATION_Y_mm);
    max_acceleration_usteps[z] = tmc4361A_ammToMicrosteps(&tmc4361[z], MAX_ACCELERATION_Z_mm);

    max_velocity_usteps[x] = tmc4361A_vmmToMicrosteps(&tmc4361[x], MAX_VELOCITY_X_mm);
    max_velocity_usteps[y] = tmc4361A_vmmToMicrosteps(&tmc4361[y], MAX_VELOCITY_Y_mm);
    max_velocity_usteps[z] = tmc4361A_vmmToMicrosteps(&tmc4361[z], MAX_VELOCITY_Z_mm);

    for (int i = 0; i < STAGE_AXES; i++) {
        // initialize ramp with default values
        tmc4361A_setMaxSpeed(&tmc4361[i], max_velocity_usteps[i]);
        tmc4361A_setMaxAcceleration(&tmc4361[i], max_acceleration_usteps[i]);
        tmc4361[i].rampParam[ASTART_IDX] = 0;
        tmc4361[i].rampParam[DFINAL_IDX] = 0;
        tmc4361A_sRampInit(&tmc4361[i]);
    }

    // homing switch settings
    tmc4361A_enableHomingLimit(&tmc4361[x], limit_switch_homing_polarity(x), TMC4361_homing_sw[x], home_safety_margin[x]);
    tmc4361A_enableHomingLimit(&tmc4361[y], limit_switch_homing_polarity(y), TMC4361_homing_sw[y], home_safety_margin[y]);
    tmc4361A_enableHomingLimit(&tmc4361[z], limit_switch_homing_polarity(z), TMC4361_homing_sw[z], home_safety_margin[z]);

    // DAC init
    set_DAC8050x_config();
    set_DAC8050x_default_gain();

    // reset trigger mode to normal
    trigger_mode = 0;

    // Encoder reporting is a host-session diagnostic: a freshly initialised
    // controller sends the shipping packet until a host asks otherwise.
    encoder_report_axis = 0xFF;
    encoder_report_mode = ENCODER_REPORT_OFF;
    X_use_encoder = false;
    Y_use_encoder = false;
    Z_use_encoder = false;

    // The control panel is unlocked (1.8; SET_PANEL_LOCK is not saved)
    panel_locked_by_host = false;

    // The focus wheel goes back to its saved power-up mode (1.8). focusPosition was zeroed above, which
    // is what DRIVES_Z resumes from here: no resync from Z's target.
    if (focus_wheel_power_up_mode == FOCUS_WHEEL_TO_HOST && focus_wheel_mode != FOCUS_WHEEL_TO_HOST)
        focus_wheel_host_count = 0;
    focus_wheel_mode = focus_wheel_power_up_mode;
}

void callback_reset()
{
    seq_transport_reset();  // a running sequence is aborted through the engine
    // Startup state (1.9): RESET deliberately leaves homing_validity alone - the homed flags and the configuration
    // signature survive it. It writes no XACTUAL and touches no driver, so a stage homed before RESET is still homed
    // after it, and a relaunched host that sends RESET can still be told so.
    mcu_cmd_execution_in_progress = false;
    X_commanded_movement_in_progress = false;
    Y_commanded_movement_in_progress = false;
    Z_commanded_movement_in_progress = false;
    W_commanded_movement_in_progress = false;
    W2_commanded_movement_in_progress = false;
    is_homing_X = false;
    is_homing_Y = false;
    is_homing_Z = false;
    is_homing_W = false;
    is_homing_W2 = false;
    is_homing_XY = false;
    home_X_found = false;
    home_Y_found = false;
    home_Z_found = false;
    home_W_found = false;
    home_W2_found = false;
    is_preparing_for_homing_X = false;
    is_preparing_for_homing_Y = false;
    is_preparing_for_homing_Z = false;
    is_preparing_for_homing_W = false;
    is_preparing_for_homing_W2 = false;
    cmd_id = 0;
    trigger_mode = 0;

    // Firmware 1.6 settings go back to their defaults: a fresh host must see the
    // shipping packet and the 1.5 move behaviour until it asks otherwise.
    encoder_report_axis = 0xFF;
    encoder_report_mode = ENCODER_REPORT_OFF;
    X_use_encoder = false;
    Y_use_encoder = false;
    Z_use_encoder = false;
    // Firmware 1.8: the focus wheel goes back to its saved power-up mode (encoder reporting is off by now),
    // and the control panel is unlocked (SET_PANEL_LOCK is not saved)
    focus_wheel_enter(focus_wheel_power_up_mode);
    panel_locked_by_host = false;
    for (uint8_t i = 0; i < TOTAL_AXES; i++)
    {
        completion_window_units[i] = 0;
        tmc4361[i].ramp_profile = RAMP_PROFILE_SSHAPE;   // written by the next tmc4361A_sRampInit()
    }
}
