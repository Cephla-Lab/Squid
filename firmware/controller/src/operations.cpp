#include "operations.h"

#include "tmc/drivers/stepper_driver.h"   // DRIVER_UNKNOWN, tmc_driver_ready
#include "limit_switches.h"                 // limit_switches_read*: homing and limit stops ignore disabled inputs
#include "trigger_pins.h"

/*
  THE OPERATOR-DRIVEN MOTION PATHS ARE PART OF THE FAIL-SAFE.

  stage_commands.cpp rejects host move commands on an axis whose driver the
  probe could not identify. The three gates below close the other door: the
  joystick and the focus wheel command motion directly, from the panel's UART
  packets, without going through a command callback at all.

  Leaving them open would be worse than an oversight. Rejecting the host's
  moves means *_commanded_movement_in_progress never becomes true on that axis,
  which is one of the conditions the joystick blocks wait for — so the guards in
  stage_commands.cpp hold the joystick gate PERMANENTLY OPEN on exactly the axis
  they just locked. The realistic sequence: X probes DRIVER_UNKNOWN on a
  mis-populated board, the host's MOVE_X comes back CMD_EXECUTION_ERROR, the
  operator reads that as "X is inhibited" and reaches for the joystick to jog it
  by hand — and X moves at whatever current its power stage happens to be
  strapped to, because tmc_driver_init() has no DRIVER_UNKNOWN arm and never
  configured it.

  These gates are SILENT: they must not touch mcu_cmd_execution_status. The
  joystick and focus wheel are not host commands and have no command status of
  their own, so writing CMD_EXECUTION_ERROR here would attribute a hardware
  fault to whatever unrelated command the host last sent. That is the one
  behavioural difference from the axis_driver_ready helper in
  stage_commands.cpp, which exists to report exactly that status.
*/

// TODO: move the movement direction sign from configuration.txt (python) to the firmware (with
// setPinsInverted() so that homing_direction_X, homing_direction_Y, homing_direction_Z will no
// longer be needed. This way the home switches can act as limit switches - right now because
// homing_direction_ needs be set by the computer, before they're set, the home switches cannot be
// used as limit switches. Alternatively, add homing_direction_set variables.

void prepare_homing_x()
{
  if (is_preparing_for_homing_X)
  {
    if (homing_direction_X == HOME_NEGATIVE) // use the left limit switch for homing
    {
      if (limit_switches_homing_read(x, LEFT_SW) != LEFT_SW)
      {
        is_preparing_for_homing_X = false;
        is_homing_X = true;
        tmc4361A_readInt(&tmc4361[x], TMC4361A_EVENTS);
        tmc4361A_setSpeed(&tmc4361[x], tmc4361A_vmmToMicrosteps( &tmc4361[x], LEFT_DIR * HOMING_VELOCITY_X * MAX_VELOCITY_X_mm ));
      }
    }
    else // use the right limit switch for homing
    {
      if (limit_switches_homing_read(x, RGHT_SW) != RGHT_SW)
      {
        is_preparing_for_homing_X = false;
        is_homing_X = true;
        tmc4361A_readInt(&tmc4361[x], TMC4361A_EVENTS);
        tmc4361A_setSpeed(&tmc4361[x], tmc4361A_vmmToMicrosteps( &tmc4361[x], RGHT_DIR * HOMING_VELOCITY_X * MAX_VELOCITY_X_mm ));
      }
    }
  }
}

void prepare_homing_y()
{
  if (is_preparing_for_homing_Y)
  {
    if (homing_direction_Y == HOME_NEGATIVE) // use the left limit switch for homing
    {
      if (limit_switches_homing_read(y, LEFT_SW) != LEFT_SW)
      {
        is_preparing_for_homing_Y = false;
        is_homing_Y = true;
        tmc4361A_readInt(&tmc4361[y], TMC4361A_EVENTS);
        tmc4361A_setSpeed(&tmc4361[y], tmc4361A_vmmToMicrosteps( &tmc4361[y], LEFT_DIR * HOMING_VELOCITY_Y * MAX_VELOCITY_Y_mm ));
      }
    }
    else // use the right limit switch for homing
    {
      if (limit_switches_homing_read(y, RGHT_SW) != RGHT_SW)
      {
        is_preparing_for_homing_Y = false;
        is_homing_Y = true;
        tmc4361A_readInt(&tmc4361[y], TMC4361A_EVENTS);
        tmc4361A_setSpeed(&tmc4361[y], tmc4361A_vmmToMicrosteps( &tmc4361[y], RGHT_DIR * HOMING_VELOCITY_Y * MAX_VELOCITY_Y_mm ));
      }
    }
  }
}

void prepare_homing_z()
{
  if (is_preparing_for_homing_Z)
  {
    if (homing_direction_Z == HOME_NEGATIVE) // use the left limit switch for homing
    {
      if (limit_switches_homing_read(z, LEFT_SW) != LEFT_SW)
      {
        is_preparing_for_homing_Z = false;
        is_homing_Z = true;
        tmc4361A_readInt(&tmc4361[z], TMC4361A_EVENTS);
        tmc4361A_setSpeed(&tmc4361[z], tmc4361A_vmmToMicrosteps( &tmc4361[z], LEFT_DIR * HOMING_VELOCITY_Z * MAX_VELOCITY_Z_mm ));
      }
    }
    else // use the right limit switch for homing
    {
      if (limit_switches_homing_read(z, RGHT_SW) != RGHT_SW)
      {
        is_preparing_for_homing_Z = false;
        is_homing_Z = true;
        tmc4361A_readInt(&tmc4361[z], TMC4361A_EVENTS);
        tmc4361A_setSpeed(&tmc4361[z], tmc4361A_vmmToMicrosteps( &tmc4361[z], RGHT_DIR * HOMING_VELOCITY_Z * MAX_VELOCITY_Z_mm ));
      }
    }
  }
}

void prepare_homing_w()
{
  if (is_preparing_for_homing_W)
  {
    if (homing_direction_W == HOME_NEGATIVE) // use the left limit switch for homing
    {
      if (tmc4361A_readLimitSwitches(&tmc4361[w]) != 0x00)
      {
        is_preparing_for_homing_W = false;
        is_homing_W = true;
        tmc4361A_readInt(&tmc4361[w], TMC4361A_EVENTS);
        tmc4361A_setSpeed(&tmc4361[w], tmc4361A_vmmToMicrosteps( &tmc4361[w], RGHT_DIR * HOMING_VELOCITY_W ));
      }
    }
    else // use the right limit switch for homing
    {
      if (tmc4361A_readLimitSwitches(&tmc4361[w]) != 0x00)
      {
        is_preparing_for_homing_W = false;
        is_homing_W = true;
        tmc4361A_readInt(&tmc4361[w], TMC4361A_EVENTS);
        tmc4361A_setSpeed(&tmc4361[w], tmc4361A_vmmToMicrosteps( &tmc4361[w], LEFT_DIR * HOMING_VELOCITY_W ));
      }
    }
  }
}

void prepare_homing_w2()
{
  if (is_preparing_for_homing_W2)
  {
    if (homing_direction_W2 == HOME_NEGATIVE) // use the left limit switch for homing
    {
      if (tmc4361A_readLimitSwitches(&tmc4361[w2]) != 0x00)
      {
        is_preparing_for_homing_W2 = false;
        is_homing_W2 = true;
        tmc4361A_readInt(&tmc4361[w2], TMC4361A_EVENTS);
        tmc4361A_setSpeed(&tmc4361[w2], tmc4361A_vmmToMicrosteps( &tmc4361[w2], RGHT_DIR * HOMING_VELOCITY_W ));
      }
    }
    else // use the right limit switch for homing
    {
      if (tmc4361A_readLimitSwitches(&tmc4361[w2]) != 0x00)
      {
        is_preparing_for_homing_W2 = false;
        is_homing_W2 = true;
        tmc4361A_readInt(&tmc4361[w2], TMC4361A_EVENTS);
        tmc4361A_setSpeed(&tmc4361[w2], tmc4361A_vmmToMicrosteps( &tmc4361[w2], LEFT_DIR * HOMING_VELOCITY_W ));
      }
    }
  }
}

void check_homing_x()
{
  if (is_homing_X && !home_X_found)
  {
    if (homing_direction_X == HOME_NEGATIVE) // use the left limit switch for homing
    {
      if (limit_switches_homing_event(x, LEFT_SW) == LEFT_SW || limit_switches_homing_read(x, LEFT_SW) == LEFT_SW)
      {
        home_X_found = true;
        us_since_x_home_found = 0;
        tmc4361[x].xmin = tmc4361A_readInt(&tmc4361[x], TMC4361A_X_LATCH_RD);
        // tmc4361A_writeInt(&tmc4361[x], TMC4361A_X_TARGET, tmc4361[x].xmin);
        tmc4361A_moveTo(&tmc4361[x], tmc4361[x].xmin);
        X_commanded_movement_in_progress = true;
        X_commanded_target_position = tmc4361[x].xmin;
        // turn_on_LED_matrix_pattern(matrix,ILLUMINATION_SOURCE_LED_ARRAY_FULL,30,10,10); // debug
      }
    }
    else // use the right limit switch for homing
    {
      if (limit_switches_homing_event(x, RGHT_SW) == RGHT_SW || limit_switches_homing_read(x, RGHT_SW) == RGHT_SW)
      {
        home_X_found = true;
        us_since_x_home_found = 0;
        tmc4361[x].xmax = tmc4361A_readInt(&tmc4361[x], TMC4361A_X_LATCH_RD);
        // tmc4361A_writeInt(&tmc4361[x], TMC4361A_X_TARGET, tmc4361[x].xmax);
        tmc4361A_moveTo(&tmc4361[x], tmc4361[x].xmax);
        X_commanded_movement_in_progress = true;
        X_commanded_target_position = tmc4361[x].xmax;
        // turn_on_LED_matrix_pattern(matrix,ILLUMINATION_SOURCE_LED_ARRAY_FULL,30,10,10); // debug
      }
    }
  }
}

void check_homing_y()
{
  if (is_homing_Y && !home_Y_found)
  {
    if (homing_direction_Y == HOME_NEGATIVE) // use the left limit switch for homing
    {
      if (limit_switches_homing_event(y, LEFT_SW) == LEFT_SW || limit_switches_homing_read(y, LEFT_SW) == LEFT_SW)
      {
        home_Y_found = true;
        us_since_y_home_found = 0;
        tmc4361[y].xmin = tmc4361A_readInt(&tmc4361[y], TMC4361A_X_LATCH_RD);
        // tmc4361A_writeInt(&tmc4361[y], TMC4361A_X_TARGET, tmc4361[y].xmin);
        tmc4361A_moveTo(&tmc4361[y], tmc4361[y].xmin);
        Y_commanded_movement_in_progress = true;
        Y_commanded_target_position = tmc4361[y].xmin;
        // turn_on_LED_matrix_pattern(matrix,ILLUMINATION_SOURCE_LED_ARRAY_FULL,30,10,10); // debug
      }
    }
    else // use the right limit switch for homing
    {
      if (limit_switches_homing_event(y, RGHT_SW) == RGHT_SW || limit_switches_homing_read(y, RGHT_SW) == RGHT_SW)
      {
        home_Y_found = true;
        us_since_y_home_found = 0;
        tmc4361[y].xmax = tmc4361A_readInt(&tmc4361[y], TMC4361A_X_LATCH_RD);
        // tmc4361A_writeInt(&tmc4361[y], TMC4361A_X_TARGET, tmc4361[y].xmax);
        tmc4361A_moveTo(&tmc4361[y], tmc4361[y].xmax);
        Y_commanded_movement_in_progress = true;
        Y_commanded_target_position = tmc4361[y].xmax;
        // turn_on_LED_matrix_pattern(matrix,ILLUMINATION_SOURCE_LED_ARRAY_FULL,30,10,10); // debug
      }
    }
  }
}

void check_homing_z()
{
  if (is_homing_Z && !home_Z_found)
  {
    if (homing_direction_Z == HOME_NEGATIVE) // use the left limit switch for homing
    {
      if (limit_switches_homing_event(z, LEFT_SW) == LEFT_SW || limit_switches_homing_read(z, LEFT_SW) == LEFT_SW)
      {
        home_Z_found = true;
        us_since_z_home_found = 0;
        tmc4361[z].xmin = tmc4361A_readInt(&tmc4361[z], TMC4361A_X_LATCH_RD);
        // tmc4361A_writeInt(&tmc4361[z], TMC4361A_X_TARGET, tmc4361[z].xmin);
        tmc4361A_moveTo(&tmc4361[z], tmc4361[z].xmin);
        Z_commanded_movement_in_progress = true;
        Z_commanded_target_position = tmc4361[z].xmin;
        // turn_on_LED_matrix_pattern(matrix,ILLUMINATION_SOURCE_LED_ARRAY_FULL,30,10,10); // debug
      }
    }
    else // use the right limit switch for homing
    {
      if (limit_switches_homing_event(z, RGHT_SW) == RGHT_SW || limit_switches_homing_read(z, RGHT_SW) == RGHT_SW)
      {
        home_Z_found = true;
        us_since_z_home_found = 0;
        tmc4361[z].xmax = tmc4361A_readInt(&tmc4361[z], TMC4361A_X_LATCH_RD);
        //tmc4361A_writeInt(&tmc4361[z], TMC4361A_X_TARGET, tmc4361[z].xmax);
        tmc4361A_moveTo(&tmc4361[z], tmc4361[z].xmax);
        Z_commanded_movement_in_progress = true;
        Z_commanded_target_position = tmc4361[z].xmax;
        // turn_on_LED_matrix_pattern(matrix,ILLUMINATION_SOURCE_LED_ARRAY_FULL,30,10,10); // debug
      }
    }
  }
}

void check_homing_w()
{
  if (is_homing_W && !home_W_found)
  {
    if (homing_direction_W == HOME_NEGATIVE) // use the left limit switch for homing
    {
      if (tmc4361A_readLimitSwitches(&tmc4361[w]) == 0x00)
      {
        home_W_found = true;
        us_since_w_home_found = 0;
        if (enable_filterwheel == true) {
          tmc4361[w].xmin = tmc4361A_readInt(&tmc4361[w], TMC4361A_X_LATCH_RD);
          tmc4361A_setCurrentPosition(&tmc4361[w], tmc4361[w].xmin);
        }
        W_commanded_movement_in_progress = true;
        W_commanded_target_position = tmc4361[w].xmin;
      }
    }
    else // use the right limit switch for homing
    {
      if (tmc4361A_readLimitSwitches(&tmc4361[w]) == 0x00)
      {
        home_W_found = true;
        us_since_w_home_found = 0;
        if (enable_filterwheel == true) {
          tmc4361[w].xmax = tmc4361A_readInt(&tmc4361[w], TMC4361A_X_LATCH_RD);
          tmc4361A_setCurrentPosition(&tmc4361[w], tmc4361[w].xmax);
        }
        W_commanded_movement_in_progress = true;
        W_commanded_target_position = tmc4361[w].xmax;
      }
    }
  }
}

void check_homing_w2()
{
  if (is_homing_W2 && !home_W2_found)
  {
    if (homing_direction_W2 == HOME_NEGATIVE) // use the left limit switch for homing
    {
      if (tmc4361A_readLimitSwitches(&tmc4361[w2]) == 0x00)
      {
        home_W2_found = true;
        us_since_w2_home_found = 0;
        if (enable_filterwheel_w2 == true) {
          tmc4361[w2].xmin = tmc4361A_readInt(&tmc4361[w2], TMC4361A_X_LATCH_RD);
          tmc4361A_setCurrentPosition(&tmc4361[w2], tmc4361[w2].xmin);
        }
        W2_commanded_movement_in_progress = true;
        W2_commanded_target_position = tmc4361[w2].xmin;
      }
    }
    else // use the right limit switch for homing
    {
      if (tmc4361A_readLimitSwitches(&tmc4361[w2]) == 0x00)
      {
        home_W2_found = true;
        us_since_w2_home_found = 0;
        if (enable_filterwheel_w2 == true) {
          tmc4361[w2].xmax = tmc4361A_readInt(&tmc4361[w2], TMC4361A_X_LATCH_RD);
          tmc4361A_setCurrentPosition(&tmc4361[w2], tmc4361[w2].xmax);
        }
        W2_commanded_movement_in_progress = true;
        W2_commanded_target_position = tmc4361[w2].xmax;
      }
    }
  }
}

void finalize_homing_x()
{
  if (is_homing_X && home_X_found && ( tmc4361A_currentPosition(&tmc4361[x]) == tmc4361A_targetPosition(&tmc4361[x]) || us_since_x_home_found > 500 * 1000 ) )
  {
    tmc4361A_setCurrentPosition(&tmc4361[x], 0);
    // Startup state (1.9): homed if the home was armed and power and driver stayed good. Protocol axis AXIS_X, not x.
    hv_home_complete(&homing_validity, AXIS_X, digitalRead(pin_PG));
    if (stage_PID_enabled[AXIS_X])
      tmc4361A_set_PID(&tmc4361[AXIS_X], PID_BPG0);
    X_pos = 0;
    is_homing_X = false;
    X_commanded_movement_in_progress = false;
    X_commanded_target_position = 0;
    if (is_homing_XY == false)
      mcu_cmd_execution_in_progress = false;
  }
}

void finalize_homing_y()
{
  if (is_homing_Y && home_Y_found && ( tmc4361A_currentPosition(&tmc4361[y]) == tmc4361A_targetPosition(&tmc4361[y]) || us_since_y_home_found > 500 * 1000 ) )
  {
    tmc4361A_setCurrentPosition(&tmc4361[y], 0);
    // Startup state (1.9): homed if the home was armed and power and driver stayed good. Protocol axis AXIS_Y, not y.
    hv_home_complete(&homing_validity, AXIS_Y, digitalRead(pin_PG));
    if (stage_PID_enabled[AXIS_Y])
      tmc4361A_set_PID(&tmc4361[AXIS_Y], PID_BPG0);
    Y_pos = 0;
    is_homing_Y = false;
    Y_commanded_movement_in_progress = false;
    Y_commanded_target_position = 0;
    if (is_homing_XY == false)
      mcu_cmd_execution_in_progress = false;
  }
}

void finalize_homing_z()
{
  if (is_homing_Z && home_Z_found && ( tmc4361A_currentPosition(&tmc4361[z]) == tmc4361A_targetPosition(&tmc4361[z]) || us_since_z_home_found > 500 * 1000 ) )
  {
    tmc4361A_setCurrentPosition(&tmc4361[z], 0);
    // Startup state (1.9): homed if the home was armed and power and driver stayed good. Protocol axis AXIS_Z, not z.
    hv_home_complete(&homing_validity, AXIS_Z, digitalRead(pin_PG));
    if (stage_PID_enabled[AXIS_Z])
      tmc4361A_set_PID(&tmc4361[AXIS_Z], PID_BPG0);
    Z_pos = 0;
    focusPosition = 0;
    is_homing_Z = false;
    Z_commanded_movement_in_progress = false;
    Z_commanded_target_position = 0;
    mcu_cmd_execution_in_progress = false;
  }
}

void finalize_homing_w()
{
  if (is_homing_W && home_W_found && ( tmc4361A_currentPosition(&tmc4361[w]) == tmc4361A_targetPosition(&tmc4361[w]) || us_since_w_home_found > 500 * 1000 ) )
  {
    if (enable_filterwheel == true) {
      // Anchor the driver coordinate to 0 at the home reference so the
      // host can target absolute slot positions via MOVETO_W.
      tmc4361A_setCurrentPosition(&tmc4361[w], 0);
      tmc4361A_write_encoder(&tmc4361[w], 0);
      if (stage_PID_enabled[w])
        tmc4361A_set_PID(&tmc4361[w], PID_BPG0);
      // The filter wheel is ROTARY (no travel end-stop) -- the linear-stage
      // [xmin,xmax] range gate in tmc4361A_moveTo does not apply to it. Homing
      // leaves xmin = L - C (L = press-latch position, C = release-detect
      // position); a stale/mis-ordered latch makes xmin exceed the small absolute
      // post-home offset target, so MOVETO_W is wrongly rejected with
      // CMD_EXECUTION_ERROR. Reset to full range so valid rotary moves are never
      // range-rejected. Safe: W xmin/xmax are written only in check_homing_w and
      // consumed only by the moveTo range check (check_limits acts on X/Y/Z only,
      // stopping them on a limit-switch event, and never touches W/W2).
      tmc4361[w].xmin = INT32_MIN;
      tmc4361[w].xmax = INT32_MAX;
    }
    W_pos = 0;
    is_homing_W = false;
    W_commanded_movement_in_progress = false;
    W_commanded_target_position = 0;
    mcu_cmd_execution_in_progress = false;
  }
}

void finalize_homing_w2()
{
  if (is_homing_W2 && home_W2_found && ( tmc4361A_currentPosition(&tmc4361[w2]) == tmc4361A_targetPosition(&tmc4361[w2]) || us_since_w2_home_found > 500 * 1000 ) )
  {
    if (enable_filterwheel_w2 == true) {
      tmc4361A_setCurrentPosition(&tmc4361[w2], 0);
      tmc4361A_write_encoder(&tmc4361[w2], 0);
      if (stage_PID_enabled[w2])
        tmc4361A_set_PID(&tmc4361[w2], PID_BPG0);
      // Rotary wheel: no travel end-stop -> full range (see finalize_homing_w).
      tmc4361[w2].xmin = INT32_MIN;
      tmc4361[w2].xmax = INT32_MAX;
    }
    W2_pos = 0;
    is_homing_W2 = false;
    W2_commanded_movement_in_progress = false;
    W2_commanded_target_position = 0;
    mcu_cmd_execution_in_progress = false;
  }
}

void finalize_homing_xy()
{
  if (is_homing_XY && home_X_found && !is_homing_X && home_Y_found && !is_homing_Y)
  {
    is_homing_XY = false;
    mcu_cmd_execution_in_progress = false;
  }
}

void do_camera_trigger()
{
  for (int camera_channel = 0; camera_channel < NUM_CAMERA_TRIGGERS; camera_channel++)
  {
    if (!trigger_asserted[camera_channel])
      continue;
    // Edge mode: fixed pulse. Level mode: hold for strobe_delay + illumination_on_time so the
    // illumination is fully contained within the trigger pulse.
    unsigned long hold_us = (trigger_mode == 0)
                                ? TRIGGER_PULSE_LENGTH_us
                                : strobe_delay[camera_channel] + illumination_on_time[camera_channel];
    if ((micros() - timestamp_trigger_rising_edge[camera_channel]) >= hold_us)
    {
      trigger_release(camera_channel);
      trigger_asserted[camera_channel] = false;
    }
  }
}

// Whether the last joystick_*_apply() left the axis jogging at the joystick's speed: the state of the
// axis, not of the stick, which the lock-out below needs (a stick centred as a command starts still
// leaves the jog running until something stops it).
static bool joystick_jogging_x = false;
static bool joystick_jogging_y = false;

// Apply the joystick's current deltas to an axis it may drive: the jog speed, or at rest the offset
// velocity if that is enabled, else a stop. Called by check_joystick() on its tick, and once with the
// deltas zeroed when the panel lock-out begins.
void joystick_x_apply()
{
  // tmc_driver_ready gates the whole block, not just the two setSpeed calls:
  // an axis that is never commanded to move has nothing for the else-branch
  // stop to halt, and a stop is itself a write to an unconfigured driver.
  if (tmc_driver_ready(&tmc4361[x]) && !X_commanded_movement_in_progress && !is_homing_X && !is_preparing_for_homing_X) //if(stepper_X.distanceToGo()==0) // only read joystick when computer commanded travel has finished - doens't work
  {
    // joystick at motion position
    joystick_jogging_x = abs(joystick_delta_x) > 0;
    if (joystick_jogging_x)
  	  tmc4361A_setSpeed( &tmc4361[x], tmc4361A_vmmToMicrosteps( &tmc4361[x], offset_velocity_x + (joystick_delta_x / 32768.0)*MAX_VELOCITY_X_mm ) );
    // joystick at rest position
    else
    {
  	  if (enable_offset_velocity)
  	    tmc4361A_setSpeed( &tmc4361[x], tmc4361A_vmmToMicrosteps( &tmc4361[x], offset_velocity_x ) );
  	  else
	    tmc4361A_stop(&tmc4361[x]); // tmc4361A_setSpeed( &tmc4361[x], 0 ) causes problems for zeroing
    }
  }
}

void joystick_y_apply()
{
  if (tmc_driver_ready(&tmc4361[y]) && !Y_commanded_movement_in_progress && !is_homing_Y && !is_preparing_for_homing_Y)
  {
    // joystick at motion position
    joystick_jogging_y = abs(joystick_delta_y) > 0;
    if (joystick_jogging_y)
  	  tmc4361A_setSpeed( &tmc4361[y], tmc4361A_vmmToMicrosteps( &tmc4361[y], offset_velocity_y + (joystick_delta_y / 32768.0)*MAX_VELOCITY_Y_mm ) );
    // joystick at rest position
    else
    {
  	  if (enable_offset_velocity)
  	    tmc4361A_setSpeed( &tmc4361[y], tmc4361A_vmmToMicrosteps( &tmc4361[y], offset_velocity_y ) );
  	  else
  	    tmc4361A_stop(&tmc4361[y]); // tmc4361A_setSpeed( &tmc4361[y], 0 ) causes problems for zeroing
    }
  }
}

void check_joystick()
{
  // Panel gone (cable pulled, panel hung or rebooting): release the stick, so a move it was driving stops
  // here through the rest-position branch below. The last update was at least JP_TIMEOUT_MS ago, so the
  // interval gate is already open.
  if (jp_check_timeout(&joystick_panel, millis()))
  {
    joystick_delta_x = 0;
    joystick_delta_y = 0;
    flag_read_joystick = true;
  }

  // Panel lock-out (panel_locked_out(), functions.cpp): an axis the joystick is jogging is brought to
  // rest in the loop pass the lock-out begins in, not at the next tick below, which a command shorter
  // than interval_send_joystick_update can end before (with the jog still running and the next live
  // packet keeping it). Decided by the axis's own jog, not by the packets, which may already show the
  // stick centred. The axis of the commanded move itself is left to the command by joystick_*_apply()'s
  // own gate.
  // The deltas are zeroed on EVERY locked pass, not only the first: back-to-back commands can hand over
  // between two passes of this function (A ends in check_position() after it, B starts in
  // process_serial_message() before it), so this function sees no unlocked pass, and a deflected packet
  // taken in between would otherwise reach the tick below during B.
  static bool locked_out_seen = false;
  if (panel_locked_out())
  {
    joystick_delta_x = 0; joystick_delta_y = 0;
    if (!locked_out_seen)
    {
      locked_out_seen = true;
      if (joystick_jogging_x)
        joystick_x_apply();
      if (joystick_jogging_y)
        joystick_y_apply();
    }
  }
  else
    locked_out_seen = false;

  if (flag_read_joystick)
  {
	if (us_since_last_joystick_update > interval_send_joystick_update)
	{
	  us_since_last_joystick_update = 0;
	  joystick_x_apply();   // read x joystick
	  joystick_y_apply();   // read y joystick
	}

    // set the read joystick flag to false
    flag_read_joystick = false;
  }
}

// do_focus_control() below re-issues focusPosition as the Z target on every loop pass. Whoever
// moved Z without going through focusPosition hands the axis back with this, and Z then stays
// where it was headed instead of being driven back to the target the focus control still held.
void focus_adopt_z_target()
{
  focusPosition = tmc4361A_targetPosition(&tmc4361[z]);
}

void do_focus_control()
{
  if (focusPosition > Z_POS_LIMIT)
    focusPosition = Z_POS_LIMIT;
  if (focusPosition < Z_NEG_LIMIT)
    focusPosition = Z_NEG_LIMIT;
  // The clamp above still runs on a rejected axis: focusPosition is written by
  // the focus wheel (functions.cpp, onJoystickPacketReceived) whether or not Z
  // can be driven, and letting it drift outside the limits would hand Z a wild
  // target the moment the axis is recovered. Only the move is gated.
  //
  // Not while a commanded Z move is in progress either. This runs every loop, so a wheel ramp
  // issued before the command's acknowledgement rewrites the ramp target: the counter ends beside
  // the command's target, check_position() never sees it there and the command stays IN_PROGRESS
  // for ever (bench 2026-09-20, reproduced on open loop and on the chip PID). The command owns the
  // axis until check_position() says so: the panel's input is dropped meanwhile (panel_locked_out(),
  // functions.cpp), and this clause keeps the every-loop re-issue itself off the ramp for the
  // command's duration, whatever focusPosition holds.
  if (tmc_driver_ready(&tmc4361[z]) && is_homing_Z == false && is_preparing_for_homing_Z == false
      && !Z_commanded_movement_in_progress)
    tmc4361A_moveTo(&tmc4361[z], focusPosition);
}

// SET_COMPLETION_WINDOW: a commanded move counts as complete once XACTUAL is within the
// axis's window of the target, while the ramp is still finishing. Off (0) for every axis
// unless the host sets it; the filter wheels use it so an exposure can start while the
// last degrees are travelled. An axis whose closed loop is enabled ignores the window:
// its completion has to wait for the encoder, which this rule knows nothing about.
static inline bool within_completion_window(uint8_t axis, int32_t position, int32_t target)
{
  if (completion_window_units[axis] == 0 || stage_PID_enabled[axis]) return false;
  // Converted with the axis's microstepping and pitch as they are NOW (see callback_set_completion_window).
  int32_t win = tmc4361A_xmmToMicrosteps(&tmc4361[axis], float(completion_window_units[axis]) / 10000.0f);
  if (win < 0) win = -win;
  if (win == 0) return false;
  int32_t d = position - target;
  return (d < 0 ? -d : d) <= win;
}

// Done: stopped exactly at the target, or inside the axis's completion window.
static inline bool commanded_move_done(uint8_t axis, int32_t target)
{
  int32_t position = tmc4361A_currentPosition(&tmc4361[axis]);
  if (position == target && !tmc4361A_isRunning(&tmc4361[axis], stage_PID_enabled[axis])) return true;
  return within_completion_window(axis, position, target);
}

void check_position()
{
  if(us_since_last_check_position > interval_check_position) {
    us_since_last_check_position = 0;
    // check if commanded position has been reached
    if (X_commanded_movement_in_progress && !is_homing_X && commanded_move_done(x, X_commanded_target_position)) // homing is handled separately
    {
      X_commanded_movement_in_progress = false;
      mcu_cmd_execution_in_progress = false || Y_commanded_movement_in_progress || Z_commanded_movement_in_progress || W_commanded_movement_in_progress || W2_commanded_movement_in_progress;
    }
    if (Y_commanded_movement_in_progress && !is_homing_Y && commanded_move_done(y, Y_commanded_target_position))
    {
      Y_commanded_movement_in_progress = false;
      mcu_cmd_execution_in_progress = false || X_commanded_movement_in_progress || Z_commanded_movement_in_progress || W_commanded_movement_in_progress || W2_commanded_movement_in_progress;
    }
    if (Z_commanded_movement_in_progress && !is_homing_Z && commanded_move_done(z, Z_commanded_target_position))
    {
      Z_commanded_movement_in_progress = false;
      mcu_cmd_execution_in_progress = false || X_commanded_movement_in_progress || Y_commanded_movement_in_progress || W_commanded_movement_in_progress || W2_commanded_movement_in_progress;
    }
    if (enable_filterwheel == true) {
      if (W_commanded_movement_in_progress && !is_homing_W && commanded_move_done(w, W_commanded_target_position))
      {
        W_commanded_movement_in_progress = false;
        mcu_cmd_execution_in_progress = false || X_commanded_movement_in_progress || Y_commanded_movement_in_progress || Z_commanded_movement_in_progress || W2_commanded_movement_in_progress;
      }
    }
    if (enable_filterwheel_w2 == true) {
      if (W2_commanded_movement_in_progress && !is_homing_W2 && commanded_move_done(w2, W2_commanded_target_position))
      {
        W2_commanded_movement_in_progress = false;
        mcu_cmd_execution_in_progress = false || X_commanded_movement_in_progress || Y_commanded_movement_in_progress || Z_commanded_movement_in_progress || W_commanded_movement_in_progress;
      }
    }
  }
}

void check_limits()
{
  if (us_since_last_check_limit > interval_check_limit) {
    us_since_last_check_limit = 0;

  	// at limit
    if (X_commanded_movement_in_progress && !is_homing_X) // homing is handled separately
    {
      uint8_t event = limit_switches_read_event(x);
      if ( ( X_direction == LEFT_DIR && event == LEFT_SW ) || ( X_direction == RGHT_DIR && event == RGHT_SW ) )
      {
        X_commanded_movement_in_progress = false;
        mcu_cmd_execution_in_progress = false || Y_commanded_movement_in_progress || Z_commanded_movement_in_progress || W_commanded_movement_in_progress || W2_commanded_movement_in_progress;
      }
    }
    if (Y_commanded_movement_in_progress && !is_homing_Y) // homing is handled separately
    {
      uint8_t event = limit_switches_read_event(y);
      if ( ( Y_direction == LEFT_DIR && event == LEFT_SW ) || ( Y_direction == RGHT_DIR && event == RGHT_SW ) )
      {
        Y_commanded_movement_in_progress = false;
        mcu_cmd_execution_in_progress = false || X_commanded_movement_in_progress || Z_commanded_movement_in_progress || W_commanded_movement_in_progress || W2_commanded_movement_in_progress;
      }
    }
    if (Z_commanded_movement_in_progress && !is_homing_Z) // homing is handled separately
    {
      uint8_t event = limit_switches_read_event(z);
      if ( ( Z_direction == LEFT_DIR && event == LEFT_SW ) || ( Z_direction == RGHT_DIR && event == RGHT_SW ) )
      {
        Z_commanded_movement_in_progress = false;
        mcu_cmd_execution_in_progress = false || X_commanded_movement_in_progress || Y_commanded_movement_in_progress || W_commanded_movement_in_progress || W2_commanded_movement_in_progress;
      }
    }
  }
}
