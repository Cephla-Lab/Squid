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
bool    tmc4361A_isRunning(TMC4361ATypeDef *t, bool) { return motor_busy[axis_of(t)]; }

/* Every motor reaches its target and comes to rest. */
static void motors_arrive()
{
  for (int a = 0; a < TOTAL_AXES; a++) { motor_pos[a] = motor_target[a]; motor_busy[a] = false; }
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

void test_a_stepper_program_is_refused_at_load_today(void)
{
  const seq::ValidationResult r = seq_load(z_program(16, 3, false));
  TEST_ASSERT_EQUAL_UINT8((uint8_t)seq::SeqError::BadStackAxis, (uint8_t)r.error);
  TEST_ASSERT_EQUAL_UINT8(AXIS_Z, r.detail);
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
  RUN_TEST(test_a_stepper_program_is_refused_at_load_today);
  RUN_TEST(test_focus_control_reissues_the_focus_target_every_pass);
  RUN_TEST(test_a_running_sequence_keeps_focus_control_off);
  return UNITY_END();
}
