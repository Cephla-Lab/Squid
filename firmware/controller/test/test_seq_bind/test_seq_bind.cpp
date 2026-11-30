/*
  The sequencer's controller binding (sequencer/seq_bind.cpp), on the real firmware sources.

  WHAT THIS PINS
  --------------
  The engine tests (test_seq_engine) run against a fake HAL. What they cannot show is what the
  REAL binding does to the motors, and what do_focus_control() does to Z around a run: it
  re-issues focusPosition as the Z target on every loop pass in which no sequence runs. Those
  two meet when a run ends, so this file runs them together: seq_bind.cpp, the engine,
  functions.cpp and operations.cpp, in the order the main loop calls them.

  HOW IT COMPILES ON THE HOST
  ---------------------------
  As test_panel_lockout does: the firmware sources are #included into this translation unit,
  after test_panel_lockout's panel_host_shim.h (the Arduino / Teensy stand-ins). The TMC4361A
  primitives are a small motor model defined below, and the exposure edge timer is a recorder.
  None of them is in env:native's build_src_filter, so nothing collides; this test must stay in
  its own directory (its own binary).

  A LOOP PASS
  -----------
  main_controller_teensy41.ino (not compiled here) runs, in this order: seq_tick(), the homing
  steps, check_joystick(), do_focus_control() unless a sequence is running, send_position_update(),
  check_position(). loop_pass() below plays the ones that matter here in that order.
*/
#include <unity.h>

#include <vector>

#include "../test_panel_lockout/panel_host_shim.h"

unsigned long tmc_test_delay_us_total = 0;   // declared by test_driver_sequence's <Arduino.h> shim

static int ready_pin_level = HIGH;           // the camera's trigger-ready input
static inline int digitalReadFast(int) { return ready_pin_level; }

#include "global_defs.cpp"
#include "globals.cpp"
#include "functions.cpp"
#include "operations.cpp"
#include "utils/joystick_panel.cpp"
#include "utils/focus_wheel.cpp"
#include "utils/panel_lock.cpp"
#include "utils/crc8.cpp"
#include "utils/homing_validity.cpp"
#include "sequencer/seq_types.cpp"
#include "sequencer/seq_engine.cpp"
#include "sequencer/seq_bind.cpp"

/* --------------------------------------------------------------- motor model */

static int32_t motor_pos[TOTAL_AXES];      // XACTUAL
static int32_t motor_target[TOTAL_AXES];   // X_TARGET
static bool motor_busy[TOTAL_AXES];        // what the chip's status says: still ramping
static int32_t pid_error[TOTAL_AXES];      // PID_E_RD: how far the encoder is from the target (closed loop)
static const int32_t PID_TOLERANCE = 4;    // the struct's target_tolerance
static unsigned stop_calls[TOTAL_AXES];
static unsigned move_calls[TOTAL_AXES];    // accepted moveTo calls
static std::vector<int32_t> z_moves;       // every accepted moveTo target on Z, in order

static int axis_of(const TMC4361ATypeDef *t) { return int(t - tmc4361); }

/* As the real one: a target outside the struct's xmin..xmax is refused and nothing is written. */
int8_t tmc4361A_moveTo(TMC4361ATypeDef *t, int32_t target)
{
  if (target < t->xmin || target > t->xmax) return ERR_OUT_OF_RANGE;
  const int a = axis_of(t);
  motor_target[a] = target;
  move_calls[a]++;
  if (a == z) z_moves.push_back(target);
  return NO_ERR;
}
/* As the real one (move(0)): the target becomes the position the motor is at. */
void tmc4361A_stop(TMC4361ATypeDef *t)
{
  const int a = axis_of(t);
  stop_calls[a]++;
  motor_target[a] = motor_pos[a];
}
int32_t tmc4361A_currentPosition(TMC4361ATypeDef *t) { return motor_pos[axis_of(t)]; }
int32_t tmc4361A_targetPosition(TMC4361ATypeDef *t) { return motor_target[axis_of(t)]; }
/* As the real one: at rest when the ramp is over and, ASKED WITH the closed loop on, the encoder is
   within the tolerance of the target as well. Asked with it off, the encoder is not looked at. */
bool tmc4361A_isRunning(TMC4361ATypeDef *t, bool pid_enable)
{
  const int a = axis_of(t);
  if (motor_busy[a]) return true;
  return pid_enable && abs(pid_error[a]) >= PID_TOLERANCE;
}

/* Every motor reaches its target and comes to rest. */
static void motors_arrive()
{
  for (int a = 0; a < TOTAL_AXES; a++) { motor_pos[a] = motor_target[a]; motor_busy[a] = false; pid_error[a] = 0; }
}

/* the rest of what functions.cpp / operations.cpp call: not on the paths under test */
void    tmc4361A_setSpeed(TMC4361ATypeDef *, int32_t) {}
int32_t tmc4361A_vmmToMicrosteps(TMC4361ATypeDef *, float mm) { return int32_t(mm * 1000); }
int32_t tmc4361A_readInt(TMC4361ATypeDef *, uint8_t) { return 0; }
void    tmc4361A_writeInt(TMC4361ATypeDef *, uint8_t, int32_t) {}
int8_t  tmc4361A_setCurrentPosition(TMC4361ATypeDef *, int32_t) { return 0; }
int32_t tmc4361A_xmmToMicrosteps(TMC4361ATypeDef *, float) { return 0; }
uint8_t tmc4361A_readLimitSwitches(TMC4361ATypeDef *) { return 0; }
uint8_t tmc4361A_readSwitchEvent(TMC4361ATypeDef *) { return 0; }
void    tmc4361A_set_PID(TMC4361ATypeDef *, uint8_t) {}
void    tmc4361A_write_encoder(TMC4361ATypeDef *, int32_t) {}
uint8_t limit_switches_homing_read(uint8_t, uint8_t) { return 0; }
uint8_t limit_switches_homing_event(uint8_t, uint8_t) { return 0; }
uint8_t limit_switches_read_event(uint8_t) { return 0; }

/* ------------------------------------------------- exposure edge timer (recorder) */

struct Exposure { seq::ExposurePlan plan; int32_t z_pos; int32_t z_target; };
static std::vector<Exposure> exposures;   // every exposure the binding scheduled, with where Z was
static unsigned cancel_all_calls;

bool event_timer_schedule(const seq::ExposurePlan &plan)
{
  exposures.push_back({plan, motor_pos[z], motor_target[z]});
  return true;
}
void event_timer_cancel_all() { cancel_all_calls++; }
bool event_timer_interlock_tripped() { return false; }
bool event_timer_arm_failed() { return false; }

/* ------------------------------------------------------------------- helpers */

static const unsigned long PASS_US = 100;   // one loop pass of virtual time

/* One pass of the main loop, in main_controller_teensy41.ino's order (see the header). */
static void loop_pass()
{
  host_micros += PASS_US;
  seq_tick();
  check_joystick();
  if (!seq_running())
    do_focus_control();
  us_since_last_check_position = interval_check_position + 1;   // check_position()'s tick is due
  check_position();
}

/* Loop until no sequence runs; the motors reach their targets after each pass. */
static void run_to_end(int max_passes = 100000)
{
  for (int i = 0; i < max_passes && seq_running(); i++) { loop_pass(); motors_arrive(); }
  TEST_ASSERT_FALSE(seq_running());
}

static seq::wire::ParsedProgram base_program(uint8_t n_channels)
{
  seq::wire::ParsedProgram p{};
  p.loop.order = (uint8_t)seq::Order::ChannelsInner;
  p.loop.z_settle_us = 500;
  p.loop.n_channels = n_channels;
  for (uint8_t i = 0; i < n_channels; i++) {
    p.channels[i].filter_wheel = seq::kNone;
    p.channels[i].illum_ttl_mask = 0;       // no laser port: the interlock does not concern the run
    p.channels[i].led_pattern = seq::kNone;
    p.channels[i].intensity_dac = seq::kNone;
    p.channels[i].exposure_us = 1000;
    p.channels[i].camera_mask = 0x01;
  }
  p.n_cameras = 1;
  p.cams[0].trigger_mode = (uint8_t)seq::TriggerMode::Level;
  p.cams[0].strobe_delay_us = 0;
  p.cams[0].readout_time_us = 1000;
  p.cams[0].ready_line = seq::kNone;
  p.cams[0].ready_active_high = 1;
  p.cams[0].readout_overlap_safe = 1;
  p.wait_timeout_us = 5000000;
  return p;
}

/* One channel, n_layers planes dz usteps apart on the Z stepper. */
static seq::wire::ParsedProgram z_program(int32_t dz, uint16_t n_layers, bool return_to_start)
{
  seq::wire::ParsedProgram p = base_program(1);
  p.loop.stack_axis_type = (uint8_t)seq::StackAxisType::Stepper;
  p.loop.stack_axis_id = AXIS_Z;
  p.loop.dz = dz;
  p.loop.n_layers = n_layers;
  p.loop.return_to_start = return_to_start ? 1 : 0;
  return p;
}

/* Two channels, 3 planes on the piezo DAC. */
static seq::wire::ParsedProgram piezo_program()
{
  seq::wire::ParsedProgram p = base_program(2);
  p.loop.stack_axis_type = (uint8_t)seq::StackAxisType::Piezo;
  p.loop.stack_axis_id = 7;
  p.loop.dz = 100;
  p.loop.n_layers = 3;
  p.loop.return_to_start = 1;
  return p;
}

static int32_t panel_wheel = 0;   // the panel's absolute wheel count, sent with every packet

/* A panel packet: the wheel count and a centred joystick. */
static void wheel_packet()
{
  uint8_t b[JP_MSG_LENGTH] = {0};
  const uint32_t wheel = uint32_t(panel_wheel);
  b[0] = wheel >> 24; b[1] = wheel >> 16; b[2] = wheel >> 8; b[3] = wheel;
  onJoystickPacketReceived(b, JP_MSG_LENGTH);
}

/* Z at rest on `position`, and the focus control agreeing with it, as after a host move. */
static void z_rests_at(int32_t position)
{
  motor_pos[z] = motor_target[z] = position;
  focusPosition = position;
  loop_pass();
  z_moves.clear();
}

/* Load and start a program; the run must have been accepted. */
static void start_run(const seq::wire::ParsedProgram &p, int32_t stack_start)
{
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqError::None, (uint8_t)seq_load(p).error);
  TEST_ASSERT_TRUE(seq_start(stack_start, seq::kAllChannels));
}

void setUp(void)
{
  seq_abort(seq::SeqError::HostAbort);   // a run a failed test left behind
  host_micros += 10000000;               // every camera deadline of the previous test has passed
  seq_tick();
  X_commanded_movement_in_progress = Y_commanded_movement_in_progress = Z_commanded_movement_in_progress = false;
  W_commanded_movement_in_progress = W2_commanded_movement_in_progress = false;
  is_homing_X = is_homing_Y = is_homing_Z = is_homing_XY = is_homing_W = is_homing_W2 = false;
  is_preparing_for_homing_X = is_preparing_for_homing_Y = is_preparing_for_homing_Z = false;
  is_preparing_for_homing_W = is_preparing_for_homing_W2 = false;
  mcu_cmd_execution_in_progress = false;
  for (int a = 0; a < TOTAL_AXES; a++) {
    tmc4361[a].driver_type = DRIVER_TMC2660;
    tmc4361[a].xmin = -1000000;
    tmc4361[a].xmax = 1000000;
    stage_PID_enabled[a] = 0;
    motor_pos[a] = motor_target[a] = 0;
    motor_busy[a] = false;
    pid_error[a] = 0;
    stop_calls[a] = move_calls[a] = 0;
  }
  Z_NEG_LIMIT = -200000;
  Z_POS_LIMIT = 200000;
  z_moves.clear();
  exposures.clear();
  cancel_all_calls = 0;
  ready_pin_level = HIGH;
  jp_reset(&joystick_panel);
  focusPosition = 0;
  focus_wheel_mode = FOCUS_WHEEL_DRIVES_Z;
  focus_wheel_host_count = 0;
  panel_locked_by_host = false;
  panel_wheel = 0;
  for (int i = 0; i < JP_CENTERED_PACKETS; i++)   // a connected, armed panel
    wheel_packet();
  focusPosition = 0;
  joystick_delta_x = joystick_delta_y = 0;
  joystick_jogging_x = joystick_jogging_y = false;
  flag_read_joystick = false;
}
void tearDown(void) {}

/* ------------------------------------------------- what the binding does today */

void test_a_piezo_program_runs_to_done_through_the_real_binding(void)
{
  loop_pass();   // focus control has issued its target (0) before the run
  const seq::wire::ParsedProgram p = piezo_program();
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqError::None, (uint8_t)seq_load(p).error);
  TEST_ASSERT_TRUE(seq_start(1000, seq::kAllChannels));
  unsigned moves_before[TOTAL_AXES];
  for (int a = 0; a < TOTAL_AXES; a++) moves_before[a] = move_calls[a];
  for (int i = 0; i < 100000; i++) {
    loop_pass();
    motors_arrive();
    if (!seq_running()) break;
    for (int a = 0; a < TOTAL_AXES; a++)
      TEST_ASSERT_EQUAL_UINT(moves_before[a], move_calls[a]);   // a piezo run moves no motor
  }
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqState::Done, (uint8_t)seq_state());
  TEST_ASSERT_EQUAL_UINT32(6, seq_progress().frames_fired);
  TEST_ASSERT_EQUAL(6, (int)exposures.size());
  for (int a = 0; a < TOTAL_AXES; a++) TEST_ASSERT_EQUAL_UINT(0, stop_calls[a]);
}

/* --------------------------------------------------- a stepper stack on Z */

void test_a_z_stepper_stack_runs_through_the_real_binding(void)
{
  z_rests_at(900);   // below the first plane, so the first plane needs travel too
  start_run(z_program(16, 3, false), 1000);
  for (int i = 0; i < 50; i++) loop_pass();   // 5 ms: far beyond the settle, but Z has not arrived
  TEST_ASSERT_EQUAL(0, (int)exposures.size());
  TEST_ASSERT_TRUE(seq_running());
  motors_arrive();
  run_to_end();
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqState::Done, (uint8_t)seq_state());
  TEST_ASSERT_EQUAL_UINT32(3, seq_progress().frames_fired);
  // the run's three moves, in order; whatever follows is the focus control holding the last plane
  TEST_ASSERT_TRUE(z_moves.size() >= 3);
  TEST_ASSERT_EQUAL_INT32(1000, z_moves[0]);
  TEST_ASSERT_EQUAL_INT32(1016, z_moves[1]);
  TEST_ASSERT_EQUAL_INT32(1032, z_moves[2]);
  for (size_t i = 3; i < z_moves.size(); i++) TEST_ASSERT_EQUAL_INT32(1032, z_moves[i]);
  // one exposure per plane, each with Z at rest on its plane
  TEST_ASSERT_EQUAL(3, (int)exposures.size());
  for (int k = 0; k < 3; k++) {
    TEST_ASSERT_EQUAL_INT32(1000 + 16 * k, exposures[k].z_pos);
    TEST_ASSERT_EQUAL_INT32(1000 + 16 * k, exposures[k].z_target);
  }
  TEST_ASSERT_EQUAL_UINT(0, stop_calls[z]);
}

/* The hand-over at the run's end and the limits are Z's: no other motor axis is a stack axis. */
void test_a_stepper_stack_on_any_axis_but_z_is_refused_at_load(void)
{
  const uint8_t others[7] = {0, 1, 3, 4, 5, 6, 7};
  for (int i = 0; i < 7; i++) {
    seq::wire::ParsedProgram p = z_program(16, 3, false);
    p.loop.stack_axis_id = others[i];
    const seq::ValidationResult r = seq_load(p);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqError::BadStackAxis, (uint8_t)r.error);
    TEST_ASSERT_EQUAL_UINT8(others[i], r.detail);
  }
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqError::None, (uint8_t)seq_load(z_program(16, 3, false)).error);
}

/* The run left Z on its last plane; the focus control, back on, must hold it there and not drive Z
   back to the target it held before the run. */
void test_focus_control_keeps_the_last_plane_when_the_run_ends(void)
{
  z_rests_at(1000);   // the host's last target
  start_run(z_program(16, 3, false), 1000);
  run_to_end();
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqState::Done, (uint8_t)seq_state());
  for (int i = 0; i < 3; i++) loop_pass();
  TEST_ASSERT_EQUAL_INT32(1032, motor_target[z]);
  TEST_ASSERT_EQUAL_INT32(1032, focusPosition);
}

/* A failure stops Z between two planes. The focus control must leave it where it stopped: it must
   neither finish the run's move nor return to the pre-run target. */
void test_a_failed_run_stops_z_and_focus_control_leaves_it_there(void)
{
  z_rests_at(1000);
  start_run(z_program(16, 3, false), 1000);
  for (int i = 0; i < 100000 && motor_target[z] != 1016; i++) { loop_pass(); if (motor_target[z] != 1016) motors_arrive(); }
  TEST_ASSERT_EQUAL_INT32(1016, motor_target[z]);   // the second plane is commanded
  motor_pos[z] = 1007;                               // ... and Z is on its way
  motor_busy[z] = true;
  seq_abort(seq::SeqError::HostAbort);
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqState::Failed, (uint8_t)seq_state());
  TEST_ASSERT_EQUAL_UINT(1, stop_calls[z]);
  for (int i = 0; i < 3; i++) loop_pass();
  TEST_ASSERT_EQUAL_INT32(1007, motor_target[z]);
  TEST_ASSERT_EQUAL_INT32(1007, focusPosition);
  TEST_ASSERT_EQUAL_UINT(1, stop_calls[z]);
}

/* The wheel during the run moves nothing, and the wheel after it starts from where the run left Z. */
void test_wheel_travel_after_a_run_starts_from_the_adopted_target(void)
{
  z_rests_at(1000);
  start_run(z_program(16, 3, false), 1000);
  loop_pass();
  motors_arrive();
  TEST_ASSERT_TRUE(seq_running());
  panel_wheel += 640;   // the operator turns the wheel during the run
  wheel_packet();
  run_to_end();
  for (int i = 0; i < 3; i++) loop_pass();
  TEST_ASSERT_EQUAL_INT32(1032, motor_target[z]);   // not 1032 + 640, and not 1000 + 640
  panel_wheel += 64;    // ... and again after it
  wheel_packet();
  loop_pass();
  TEST_ASSERT_EQUAL_INT32(1032 + 64, focusPosition);
  TEST_ASSERT_EQUAL_INT32(1032 + 64, motor_target[z]);
}

/* Only a run that moved Z takes the Z target. A run refused at RUN moved nothing, so a target the
   focus control has not issued yet (the wheel's last packet, a host move) must survive it - also
   when the run before it did move Z. */
void test_a_run_refused_at_run_after_a_z_run_adopts_nothing(void)
{
  z_rests_at(1000);
  start_run(z_program(16, 3, false), 1000);
  run_to_end();
  loop_pass();
  motors_arrive();
  TEST_ASSERT_EQUAL_INT32(1032, focusPosition);
  focusPosition = 5000;   // a new target, not yet issued to the motor
  Z_POS_LIMIT = 1040;     // the stack 1032..1064 would cross it
  TEST_ASSERT_TRUE(seq_start(1032, seq::kAllChannels));
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqState::Failed, (uint8_t)seq_state());
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqError::StackOutOfRange, seq_progress().abort_error);
  TEST_ASSERT_EQUAL_INT32(5000, focusPosition);
}

/* What bounds Z: the soft limits (do_focus_control() clamps to them once the run has ended) and
   the chip structure's range (tmc4361A_moveTo() refuses outside it). The narrower one counts. */
void test_z_limits_are_the_soft_limits_cut_by_the_chip_range(void)
{
  Z_POS_LIMIT = 2000;
  tmc4361[z].xmax = 1040;
  z_rests_at(1000);
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqError::None, (uint8_t)seq_load(z_program(16, 3, false)).error);
  TEST_ASSERT_TRUE(seq_start(1009, seq::kAllChannels));   // the last plane would be 1041
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqState::Failed, (uint8_t)seq_state());
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqError::StackOutOfRange, seq_progress().abort_error);
  TEST_ASSERT_EQUAL_UINT8(0, seq_progress().abort_detail);
  TEST_ASSERT_EQUAL(0, (int)z_moves.size());
  TEST_ASSERT_TRUE(seq_start(1008, seq::kAllChannels));   // the last plane is 1040
  run_to_end();
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqState::Done, (uint8_t)seq_state());
  TEST_ASSERT_EQUAL_UINT32(3, seq_progress().frames_fired);

  tmc4361[z].xmin = 3000;   // a chip range wholly above the soft limit: nothing is reachable
  tmc4361[z].xmax = 4000;
  TEST_ASSERT_TRUE(seq_start(1008, seq::kAllChannels));
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqError::StackOutOfRange, seq_progress().abort_error);
  TEST_ASSERT_EQUAL_UINT8(0xFF, seq_progress().abort_detail);
}

/* A host move or a homing owns its axis until it is done; a sequence must not start under it. */
void test_seq_run_is_refused_during_a_host_move_or_a_homing(void)
{
  z_rests_at(1000);
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqError::None, (uint8_t)seq_load(z_program(16, 3, false)).error);

  Z_commanded_movement_in_progress = true;
  TEST_ASSERT_FALSE(seq_start(1000, seq::kAllChannels));
  Z_commanded_movement_in_progress = false;

  is_homing_Z = true;
  TEST_ASSERT_FALSE(seq_start(1000, seq::kAllChannels));
  is_homing_Z = false;

  is_preparing_for_homing_X = true;   // another axis counts too
  TEST_ASSERT_FALSE(seq_start(1000, seq::kAllChannels));
  is_preparing_for_homing_X = false;

  TEST_ASSERT_FALSE(seq_running());
  TEST_ASSERT_EQUAL(0, (int)z_moves.size());
  TEST_ASSERT_EQUAL(0, (int)exposures.size());
  TEST_ASSERT_TRUE(seq_start(1000, seq::kAllChannels));   // and it starts once the host is done
}

/* The sequencer drives the motor directly. If it went through the commanded-movement flags,
   check_position() would clear mcu_cmd_execution_in_progress at the first plane and report the
   pending SEQ_RUN as complete in the middle of the stack. */
void test_a_run_leaves_the_commanded_movement_flags_alone(void)
{
  z_rests_at(1000);
  start_run(z_program(16, 3, false), 1000);
  mcu_cmd_execution_in_progress = true;   // the pending SEQ_RUN
  for (int i = 0; i < 100000 && seq_running(); i++) {
    loop_pass();
    motors_arrive();
    TEST_ASSERT_FALSE(X_commanded_movement_in_progress || Y_commanded_movement_in_progress ||
                      Z_commanded_movement_in_progress || W_commanded_movement_in_progress ||
                      W2_commanded_movement_in_progress);
    TEST_ASSERT_TRUE(mcu_cmd_execution_in_progress);
  }
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqState::Done, (uint8_t)seq_state());
}

/* The counter on the plane is not enough: the chip's own "running" answer has to clear as well. */
void test_z_is_in_position_only_when_the_chip_says_the_ramp_is_over(void)
{
  z_rests_at(1000);
  start_run(z_program(16, 3, false), 1000);
  loop_pass();
  motor_pos[z] = motor_target[z];   // the counter is on the plane ...
  motor_busy[z] = true;             // ... but the chip is still ramping
  for (int i = 0; i < 50; i++) loop_pass();
  TEST_ASSERT_EQUAL(0, (int)exposures.size());
  motor_busy[z] = false;
  for (int i = 0; i < 20 && exposures.empty(); i++) loop_pass();
  TEST_ASSERT_EQUAL(1, (int)exposures.size());
}

/* With the chip's closed loop on, the ramp ends before the stage is there: the encoder still has to
   come within the tolerance. The chip says so only when it is asked with the axis's closed-loop flag,
   so the binding has to pass it. */
void test_a_closed_loop_z_is_in_position_only_when_the_encoder_has_arrived(void)
{
  z_rests_at(1000);
  stage_PID_enabled[z] = 1;
  start_run(z_program(16, 3, false), 1000);
  loop_pass();
  motor_pos[z] = motor_target[z];   // the ramp is over and the counter is on the plane ...
  pid_error[z] = 40;                // ... but the encoder says the stage is not there yet
  for (int i = 0; i < 50; i++) loop_pass();
  TEST_ASSERT_EQUAL(0, (int)exposures.size());
  pid_error[z] = PID_TOLERANCE - 1;
  for (int i = 0; i < 20 && exposures.empty(); i++) loop_pass();
  TEST_ASSERT_EQUAL(1, (int)exposures.size());
}

/* Open loop: nothing closes a loop on the encoder, so what it reads holds nothing up. */
void test_an_open_loop_z_does_not_wait_for_the_encoder(void)
{
  z_rests_at(1000);
  start_run(z_program(16, 3, false), 1000);
  loop_pass();
  motor_pos[z] = motor_target[z];
  pid_error[z] = 40;
  for (int i = 0; i < 20 && exposures.empty(); i++) loop_pass();
  TEST_ASSERT_EQUAL(1, (int)exposures.size());
}

/* The mechanism behind the faults a stepper stack would meet: whatever target Z holds,
   do_focus_control() writes focusPosition over it on the next pass. */
void test_focus_control_reissues_the_focus_target_every_pass(void)
{
  focusPosition = 1000;
  loop_pass();
  TEST_ASSERT_EQUAL_INT32(1000, motor_target[z]);
  motor_target[z] = 1032;   // somebody else moved Z without telling the focus control
  loop_pass();
  TEST_ASSERT_EQUAL_INT32(1000, motor_target[z]);
}

void test_a_running_sequence_keeps_focus_control_off(void)
{
  loop_pass();
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqError::None, (uint8_t)seq_load(piezo_program()).error);
  TEST_ASSERT_TRUE(seq_start(1000, seq::kAllChannels));
  focusPosition = 777;   // as a wheel nudge that got through would leave it
  int passes_while_running = 0;
  for (int i = 0; i < 100000; i++) {
    loop_pass();
    if (!seq_running()) break;
    passes_while_running++;
    TEST_ASSERT_EQUAL_INT32(0, motor_target[z]);
  }
  TEST_ASSERT_TRUE(passes_while_running > 10);
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqState::Done, (uint8_t)seq_state());
  loop_pass();
  TEST_ASSERT_EQUAL_INT32(777, motor_target[z]);   // and back on when the run is over
}

int main(int, char **)
{
  UNITY_BEGIN();
  RUN_TEST(test_a_piezo_program_runs_to_done_through_the_real_binding);
  RUN_TEST(test_a_z_stepper_stack_runs_through_the_real_binding);
  RUN_TEST(test_a_stepper_stack_on_any_axis_but_z_is_refused_at_load);
  RUN_TEST(test_focus_control_keeps_the_last_plane_when_the_run_ends);
  RUN_TEST(test_a_failed_run_stops_z_and_focus_control_leaves_it_there);
  RUN_TEST(test_wheel_travel_after_a_run_starts_from_the_adopted_target);
  RUN_TEST(test_a_run_refused_at_run_after_a_z_run_adopts_nothing);
  RUN_TEST(test_z_limits_are_the_soft_limits_cut_by_the_chip_range);
  RUN_TEST(test_seq_run_is_refused_during_a_host_move_or_a_homing);
  RUN_TEST(test_a_run_leaves_the_commanded_movement_flags_alone);
  RUN_TEST(test_z_is_in_position_only_when_the_chip_says_the_ramp_is_over);
  RUN_TEST(test_a_closed_loop_z_is_in_position_only_when_the_encoder_has_arrived);
  RUN_TEST(test_an_open_loop_z_does_not_wait_for_the_encoder);
  RUN_TEST(test_focus_control_reissues_the_focus_target_every_pass);
  RUN_TEST(test_a_running_sequence_keeps_focus_control_off);
  return UNITY_END();
}
