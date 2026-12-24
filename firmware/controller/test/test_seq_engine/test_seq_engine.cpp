#include <unity.h>

#include "sequencer/seq_types.h"
// Include sources directly for native tests (same convention as test_crc8)
#include "sequencer/seq_engine.cpp"
#include "sequencer/seq_types.cpp"

#include "fake_hal.h"

using namespace seq;

static SeqLoop good_loop() {
    SeqLoop l{};
    l.stack_axis_type = (uint8_t)StackAxisType::Piezo;
    l.stack_axis_id = 7;  // DAC7 = piezo on current boards
    l.dz = 120;
    l.n_layers = 10;
    l.order = (uint8_t)Order::ChannelsInner;
    l.z_settle_us = 2000;
    l.return_to_start = 1;
    l.n_channels = 2;
    return l;
}

static SeqChannel good_channel() {
    SeqChannel c{};
    c.filter_wheel = kNone;
    c.filter_target = 0;
    c.illum_ttl_mask = 0x01;
    c.led_pattern = kNone;
    c.intensity_dac = 0;
    c.intensity = 30000;
    c.exposure_us = 10000;
    c.camera_mask = 0x01;
    c.z_offset = 0;
    c.flags = 0;
    return c;
}

static SeqCameraConfig cam_level() {
    SeqCameraConfig c{};
    c.trigger_mode = (uint8_t)TriggerMode::Level;
    c.strobe_delay_us = 500;
    c.readout_time_us = 20000;
    c.min_trigger_period_us = 0;
    c.ready_line = kNone;
    c.ready_active_high = 1;
    c.readout_overlap_safe = 1;
    return c;
}

static bool saw(const FakeHal& hal, const char* what) {
    for (size_t i = 0; i < hal.calls.size(); i++)
        if (hal.calls[i].what == what) return true;
    return false;
}

static int count(const FakeHal& hal, const char* what) {
    int n = 0;
    for (size_t i = 0; i < hal.calls.size(); i++)
        if (hal.calls[i].what == what) n++;
    return n;
}

// Position of the first such call, -1 when there is none.
static int index_of(const FakeHal& hal, const char* what) {
    for (size_t i = 0; i < hal.calls.size(); i++)
        if (hal.calls[i].what == what) return (int)i;
    return -1;
}

// The last thing a finished run did to the hardware: the call just before its run_ended report.
static const FakeHal::Call& last_before_run_ended(const FakeHal& hal) {
    TEST_ASSERT_TRUE(hal.calls.size() >= 2);
    TEST_ASSERT_EQUAL_STRING("run_ended", hal.calls.back().what.c_str());
    return hal.calls[hal.calls.size() - 2];
}

void setUp(void) {}
void tearDown(void) {}

// Simplest program: 1 layer, 1 channel, no filter, piezo stack axis, level trigger.
void test_single_frame_program_completes(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    l.z_settle_us = 1000;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None,
                            (uint8_t)e.load(l, ch, cams, 1).error);
    TEST_ASSERT_TRUE(e.start(hal.now_us, /*wait_timeout_us=*/5000000, 40000));
    run_until(e, hal, 2000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT32(1, e.progress().frames_fired);
    TEST_ASSERT_EQUAL(1, (int)hal.plans.size());
    const ExposurePlan& p = hal.plans[0];
    // Level semantics: illum on at assert+strobe; deassert == illum_off;
    // pulse width = strobe + exposure.
    TEST_ASSERT_EQUAL_UINT32(p.t_assert_us + 500, p.t_illum_on_us);
    TEST_ASSERT_EQUAL_UINT32(p.t_illum_on_us + 10000, p.t_illum_off_us);
    TEST_ASSERT_EQUAL_UINT32(p.t_illum_off_us, p.t_deassert_us);
}

// Illumination lead: the light goes on illum_lead_us before the exposure starts (the source's
// rise time - bench 2026-10-28: 405 nm 3.5 % dimmer at 1 ms with no lead). The trigger, the
// exposure and the readout all wait for it; the exposure is not shortened.
void test_illumination_lead_turns_the_light_on_before_the_exposure(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 2;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    ch[0].illum_lead_us = 100;
    SeqCameraConfig cams[1] = {cam_level()};  // strobe 500, exposure 10000, readout 20000
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None,
                            (uint8_t)e.load(l, ch, cams, 1).error);
    TEST_ASSERT_TRUE(e.start(hal.now_us, /*wait_timeout_us=*/5000000, 40000));
    run_until(e, hal, 2000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL(2, (int)hal.plans.size());
    const ExposurePlan& p = hal.plans[0];
    // The exposure starts at assert + strobe; the light is already on 100 us before that.
    TEST_ASSERT_EQUAL_UINT32(p.t_assert_us + 500 - 100, p.t_illum_on_us);
    TEST_ASSERT_EQUAL_UINT32(p.t_assert_us + 500 + 10000, p.t_illum_off_us);
    TEST_ASSERT_EQUAL_UINT32(p.t_illum_off_us, p.t_deassert_us);
    // The next frame waits for the readout of the delayed exposure: lead + strobe + exposure + readout.
    TEST_ASSERT_TRUE((uint32_t)(hal.plans[1].t_illum_on_us - p.t_illum_on_us) >= 100 + 500 + 10000 + 20000);
}

void test_illumination_lead_longer_than_the_strobe_delay_lights_before_the_trigger(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    ch[0].illum_lead_us = 100;
    SeqCameraConfig cams[1] = {cam_level()};
    cams[0].strobe_delay_us = 0;
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None,
                            (uint8_t)e.load(l, ch, cams, 1).error);
    TEST_ASSERT_TRUE(e.start(hal.now_us, /*wait_timeout_us=*/5000000, 40000));
    run_until(e, hal, 2000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL(1, (int)hal.plans.size());
    const ExposurePlan& p = hal.plans[0];
    TEST_ASSERT_EQUAL_UINT32(p.t_illum_on_us + 100, p.t_assert_us);  // light first, trigger 100 us later
    TEST_ASSERT_EQUAL_UINT32(p.t_assert_us + 10000, p.t_illum_off_us);
    TEST_ASSERT_EQUAL_UINT32(p.t_illum_off_us, p.t_deassert_us);
}

void test_illumination_lead_in_edge_mode_delays_the_pulse_with_the_exposure(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    ch[0].illum_lead_us = 100;
    SeqCameraConfig cams[1] = {cam_level()};
    cams[0].trigger_mode = (uint8_t)TriggerMode::Edge;  // strobe 500
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None,
                            (uint8_t)e.load(l, ch, cams, 1).error);
    TEST_ASSERT_TRUE(e.start(hal.now_us, /*wait_timeout_us=*/5000000, 40000));
    run_until(e, hal, 2000000);
    TEST_ASSERT_EQUAL(1, (int)hal.plans.size());
    const ExposurePlan& p = hal.plans[0];
    TEST_ASSERT_EQUAL_UINT32(p.t_assert_us + 500 - 100, p.t_illum_on_us);
    TEST_ASSERT_EQUAL_UINT32(p.t_assert_us + kEdgePulseUs, p.t_deassert_us);
    TEST_ASSERT_EQUAL_UINT32(p.t_assert_us + 500 + 10000, p.t_illum_off_us);  // model
}

// Piezo stack axis: layer z = DAC steps of dz; settle honored before exposure.
void test_piezo_step_and_settle_gate_exposure(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 2;
    l.n_channels = 1;
    l.dz = 120;
    l.z_settle_us = 3000;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    cams[0].readout_time_us = 5000;
    e.load(l, ch, cams, 1);
    e.start(hal.now_us, 5000000, 40000);
    run_until(e, hal, 3000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT32(2, e.progress().frames_fired);
    // DAC writes to the piezo (dac 7): layer0 = 40000, layer1 = 40120,
    // + return_to_start = 40000 at the end.
    int dac_writes = 0;
    uint16_t last = 0;
    for (auto& c : hal.calls) {
        if (c.what == "dac" && c.a == 7) {
            dac_writes++;
            last = (uint16_t)c.b;
        }
    }
    TEST_ASSERT_EQUAL(3, dac_writes);
    TEST_ASSERT_EQUAL_UINT16(40000, last);
    // Second exposure must start >= settle after the layer-1 DAC step.
    uint32_t t_dac1 = 0;
    for (auto& c : hal.calls) {
        if (c.what == "dac" && c.a == 7 && (uint16_t)c.b == 40120) t_dac1 = c.t_us;
    }
    TEST_ASSERT_TRUE(hal.plans[1].t_assert_us >= t_dac1 + 3000);
}

// Stepper stack axis: exposure gated on in_position + settle.
void test_stepper_settle_gates_exposure(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.stack_axis_type = (uint8_t)StackAxisType::Stepper;
    l.stack_axis_id = 2;  // Z
    l.n_layers = 1;
    l.n_channels = 1;
    l.z_settle_us = 4000;
    hal.move_duration_us[2] = 8000;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    e.start(0, 5000000, 100000);
    run_until(e, hal, 1000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    // assert >= move done (8000) + settle (4000); 100 µs tick quantum tolerance
    TEST_ASSERT_TRUE(hal.plans[0].t_assert_us >= 12000);
    TEST_ASSERT_TRUE(hal.plans[0].t_assert_us <= 12300);
}

// Filter-wheel move longer than z move dominates the WAIT.
void test_filter_wheel_gates_exposure(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    l.z_settle_us = 0;
    SeqChannel ch[1] = {good_channel()};
    ch[0].filter_wheel = 3;  // FILTER1 axis id
    ch[0].filter_target = 5;
    hal.move_duration_us[3] = 50000;
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    e.start(0, 5000000, 40000);
    run_until(e, hal, 1000000);
    TEST_ASSERT_TRUE(hal.plans[0].t_assert_us >= 50000);
    // Filter move command must have been issued at PREP time (t=0), not lazily:
    // calls[0] = dac (piezo target), calls[1] = move (filter wheel).
    TEST_ASSERT_EQUAL_STRING("move", hal.calls[1].what.c_str());
    TEST_ASSERT_EQUAL_UINT32(0, hal.calls[1].t_us);
}

// Model-based readiness: second frame waits out readout_time even though motion is
// instant.
void test_model_readiness_spaces_triggers(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 2;
    l.n_channels = 1;
    l.dz = 0;
    l.z_settle_us = 0;
    SeqChannel ch[1] = {good_channel()};      // exposure 10000
    SeqCameraConfig cams[1] = {cam_level()};  // strobe 500, readout 20000
    e.load(l, ch, cams, 1);
    e.start(0, 5000000, 40000);
    run_until(e, hal, 2000000);
    TEST_ASSERT_EQUAL(2, (int)hal.plans.size());
    uint32_t end0 = hal.plans[0].t_deassert_us;  // = assert0 + 10500
    TEST_ASSERT_TRUE(hal.plans[1].t_assert_us >= end0 + 20000);
}

// THE core feature: next channel's filter move starts at exposure end (readout
// begins), NOT after readout completes. Saves (filter_move ∥ readout) per frame.
void test_filter_move_overlaps_readout(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 2;
    l.z_settle_us = 0;
    l.dz = 0;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    ch[0].filter_wheel = 3;
    ch[0].filter_target = 1;
    ch[1].filter_wheel = 3;
    ch[1].filter_target = 2;
    hal.move_duration_us[3] = 15000;
    SeqCameraConfig cams[1] = {cam_level()};  // strobe 500, exposure 10000, readout 20000
    e.load(l, ch, cams, 1);
    e.start(0, 5000000, 40000);
    run_until(e, hal, 2000000);
    // exposure0 ends at assert0 + 10500; find the filter move to pos 2:
    uint32_t end0 = hal.plans[0].t_deassert_us;
    uint32_t t_move2 = 0;
    for (auto& c : hal.calls) {
        if (c.what == "move" && c.a == 3 && c.b == 2) t_move2 = c.t_us;
    }
    // within a tick of exposure end — i.e., DURING readout:
    TEST_ASSERT_TRUE(t_move2 >= end0 && t_move2 <= end0 + 200);
    // and frame1 fires when BOTH readout (end0+20000) and move (t_move2+15000) done:
    TEST_ASSERT_TRUE(hal.plans[1].t_assert_us >= end0 + 20000);
    TEST_ASSERT_TRUE(hal.plans[1].t_assert_us <= end0 + 20000 + 200);
}

// Z step for the next layer also overlaps the last channel's readout.
void test_z_step_overlaps_readout_between_layers(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 2;
    l.n_channels = 1;  // piezo dz = 120
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    e.start(0, 5000000, 40000);
    run_until(e, hal, 2000000);
    uint32_t end0 = hal.plans[0].t_deassert_us;
    uint32_t t_dac1 = 0;
    for (auto& c : hal.calls) {
        if (c.what == "dac" && c.a == 7 && (uint16_t)c.b == 40120) t_dac1 = c.t_us;
    }
    TEST_ASSERT_TRUE(t_dac1 >= end0 && t_dac1 <= end0 + 200);
}

// Z_INNER order: full stack of channel 0, then channel 1; per-channel z_offset applied.
void test_z_inner_order_and_z_offset(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 2;
    l.n_channels = 2;
    l.order = (uint8_t)Order::ZInner;
    l.z_settle_us = 0;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    ch[1].z_offset = 40;  // channel 1 offset
    SeqCameraConfig cams[1] = {cam_level()};
    cams[0].readout_time_us = 0;
    e.load(l, ch, cams, 1);
    e.start(0, 5000000, 40000);
    run_until(e, hal, 3000000);
    TEST_ASSERT_EQUAL_UINT32(4, e.progress().frames_fired);
    // Piezo targets in order: 40000, 40120 (ch0 L0,L1), 40040, 40160 (ch1 L0,L1),
    // then 40000 (return_to_start).
    std::vector<uint16_t> targets;
    for (auto& c : hal.calls) {
        if (c.what == "dac" && c.a == 7) targets.push_back((uint16_t)c.b);
    }
    uint16_t expect[5] = {40000, 40120, 40040, 40160, 40000};
    TEST_ASSERT_EQUAL(5, (int)targets.size());
    for (int i = 0; i < 5; i++) TEST_ASSERT_EQUAL_UINT16(expect[i], targets[i]);
}

// SEQ_RUN channel selector (2026-11-01): a run may image ONE channel of the committed program, so a
// Z FIRST stack is one burst per channel without a program upload per burst. The selected channel's
// planes (its z offset included), its exposure, and the return to start; nothing of the others.
void test_a_selected_channel_runs_alone(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 3;
    l.n_channels = 2;
    l.z_settle_us = 0;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    ch[1].z_offset = 40;
    ch[1].exposure_us = 25000;
    SeqCameraConfig cams[1] = {cam_level()};
    cams[0].readout_time_us = 0;
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(0, 5000000, 40000, /*channel=*/1));
    run_until(e, hal, 3000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT32(3, e.progress().frames_fired);
    TEST_ASSERT_EQUAL_UINT8(1, e.progress().total_channels);
    TEST_ASSERT_EQUAL(3, (int)hal.plans.size());
    for (int i = 0; i < 3; i++)
        TEST_ASSERT_EQUAL_UINT32(25000, hal.plans[i].t_illum_off_us - hal.plans[i].t_illum_on_us);
    std::vector<uint16_t> targets;
    for (auto& c : hal.calls) {
        if (c.what == "dac" && c.a == 7) targets.push_back((uint16_t)c.b);
    }
    uint16_t expect[4] = {40040, 40160, 40280, 40000};  // channel 1's three planes, then return_to_start
    TEST_ASSERT_EQUAL(4, (int)targets.size());
    for (int i = 0; i < 4; i++) TEST_ASSERT_EQUAL_UINT16(expect[i], targets[i]);
}

// The laser interlock concerns a run only if the run lights a TTL port: with the channel selector that is
// the selected channel's mask, not the program's (seq_bind.cpp aborts on run_uses_ttl()).
void test_run_uses_ttl_follows_the_selected_channel(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 2;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    ch[1].illum_ttl_mask = 0;  // LED-matrix only
    ch[1].led_pattern = 1;
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 40000, /*channel=*/1));
    TEST_ASSERT_FALSE(e.run_uses_ttl());
    run_until(e, hal, hal.now_us + 1000000);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 40000, /*channel=*/0));
    TEST_ASSERT_TRUE(e.run_uses_ttl());
    run_until(e, hal, hal.now_us + 1000000);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 40000));
    TEST_ASSERT_TRUE(e.run_uses_ttl());
}

void test_a_selector_past_the_last_channel_fails_before_any_move(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_channels = 2;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(0, 5000000, 40000, /*channel=*/2));
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::BadChannel, e.progress().abort_error);
    TEST_ASSERT_EQUAL_UINT8(2, e.progress().abort_detail);
    TEST_ASSERT_FALSE(saw(hal, "dac"));
    TEST_ASSERT_EQUAL(0, (int)hal.plans.size());
}

void test_edge_mode_pulse_and_modeled_exposure_end(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    cams[0].trigger_mode = (uint8_t)TriggerMode::Edge;  // strobe 500
    e.load(l, ch, cams, 1);
    e.start(0, 5000000, 40000);
    run_until(e, hal, 1000000);
    const ExposurePlan& p = hal.plans[0];
    TEST_ASSERT_EQUAL_UINT32(p.t_assert_us + kEdgePulseUs, p.t_deassert_us);  // 50 µs
    TEST_ASSERT_EQUAL_UINT32(p.t_assert_us + 500 + 10000, p.t_illum_off_us);  // model
}

// Two cameras, different strobe delays: both scheduled at the same assert instant;
// the step is one frame event; readiness tracked per camera. The channel lights the LED
// matrix: a TTL channel's cameras must share a strobe delay (seq::validate).
void test_two_cameras_simultaneous_exposure(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    ch[0].camera_mask = 0x03;
    ch[0].illum_ttl_mask = 0;
    ch[0].led_pattern = 1;
    SeqCameraConfig cams[2] = {cam_level(), cam_level()};
    cams[1].strobe_delay_us = 2000;
    cams[1].readout_time_us = 40000;
    e.load(l, ch, cams, 2);
    e.start(0, 5000000, 40000);
    run_until(e, hal, 1000000);
    TEST_ASSERT_EQUAL(2, (int)hal.plans.size());
    TEST_ASSERT_EQUAL_UINT32(hal.plans[0].t_assert_us, hal.plans[1].t_assert_us);
    TEST_ASSERT_EQUAL_UINT32(1, e.progress().frames_fired);  // one step = one frame event
}

void test_ready_line_blocks_until_asserted(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    l.z_settle_us = 0;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    cams[0].ready_line = 0;
    cams[0].ready_active_high = 1;
    hal.ready_lines[0] = false;
    e.load(l, ch, cams, 1);
    e.start(0, 5000000, 40000);
    run_until(e, hal, 30000);
    TEST_ASSERT_EQUAL(0, (int)hal.plans.size());  // still gated
    hal.ready_lines[0] = true;
    run_until(e, hal, 60000);
    TEST_ASSERT_EQUAL(1, (int)hal.plans.size());
    TEST_ASSERT_TRUE(hal.plans[0].t_assert_us >= 30000);
}

// Stuck ready-line check: a camera with a ready line is BUSY from its exposure until its readout ends. A line
// that still reads "ready" and was never seen busy since the trigger is not a fast camera - it is
// a stuck line (shorted cable, an output that was never configured): gating on it would fire the
// next trigger without waiting. Bench 2026-09-20: an unconfigured Fusion BT output sits at the
// level that means READY.
static void two_channel_ready_line_program(SeqLoop* l, SeqChannel* ch, SeqCameraConfig* cams) {
    *l = good_loop();
    l->n_layers = 1;
    l->n_channels = 2;
    l->z_settle_us = 0;
    ch[0] = good_channel();
    ch[1] = good_channel();
    cams[0] = cam_level();
    cams[0].ready_line = 0;
    cams[0].ready_active_high = 1;
}

void test_ready_line_stuck_at_ready_fails_after_the_first_frame(void) {
    FakeHal hal;  // ready_lines[0] stays true: never busy
    SeqEngine e(hal);
    SeqLoop l;
    SeqChannel ch[2];
    SeqCameraConfig cams[1];
    two_channel_ready_line_program(&l, ch, cams);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None, (uint8_t)e.load(l, ch, cams, 1).error);
    TEST_ASSERT_TRUE(e.start(0, 5000000, 40000));
    run_until(e, hal, 200000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::ReadyLineStuck, e.progress().abort_error);
    TEST_ASSERT_EQUAL_UINT8(0, e.progress().abort_detail);  // the camera whose line is stuck
    TEST_ASSERT_EQUAL_UINT32(1, e.progress().frames_fired);  // the second trigger never fired
    TEST_ASSERT_EQUAL(1, (int)hal.plans.size());
    TEST_ASSERT_TRUE(saw(hal, "all_off"));
}

void test_a_run_after_a_stuck_ready_line_starts_clean(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l;
    SeqChannel ch[2];
    SeqCameraConfig cams[1];
    two_channel_ready_line_program(&l, ch, cams);
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(0, 5000000, 40000));
    run_until(e, hal, 200000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::ReadyLineStuck, e.progress().abort_error);
    // the cable is fixed: the camera now goes busy as it should
    hal.model_camera_busy = true;
    hal.busy_latency_us = 50;
    hal.busy_readout_us = 11000;
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 40000));
    run_until(e, hal, 600000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT32(2, e.progress().frames_fired);
}

void test_ready_line_that_goes_busy_after_each_trigger_runs_to_done(void) {
    FakeHal hal;
    hal.model_camera_busy = true;
    hal.busy_latency_us = 50;
    hal.busy_readout_us = 11000;
    SeqEngine e(hal);
    SeqLoop l;
    SeqChannel ch[2];
    SeqCameraConfig cams[1];
    two_channel_ready_line_program(&l, ch, cams);
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(0, 5000000, 40000));
    run_until(e, hal, 400000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None, e.progress().abort_error);
    TEST_ASSERT_EQUAL_UINT32(2, e.progress().frames_fired);
    // the second trigger waited for the camera, not for a model
    TEST_ASSERT_TRUE(hal.plans[1].t_assert_us >= hal.plans[0].t_deassert_us + 11000);
}

void test_a_slow_ready_line_gets_time_to_go_busy_before_it_is_called_stuck(void) {
    // A very short exposure and a line that only goes busy 500 us after the trigger: when the
    // exposure ends the line still reads ready. That is latency, not a stuck line.
    FakeHal hal;
    hal.model_camera_busy = true;
    hal.busy_latency_us = 500;
    hal.busy_readout_us = 5000;
    SeqEngine e(hal);
    SeqLoop l;
    SeqChannel ch[2];
    SeqCameraConfig cams[1];
    two_channel_ready_line_program(&l, ch, cams);
    ch[0].exposure_us = 100;
    ch[1].exposure_us = 100;
    cams[0].strobe_delay_us = 0;
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(0, 5000000, 40000));
    run_until(e, hal, 100000, /*step_us=*/20);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT32(2, e.progress().frames_fired);
}

void test_wait_timeout_aborts_with_all_off(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    cams[0].ready_line = 0;
    hal.ready_lines[0] = false;  // never ready
    e.load(l, ch, cams, 1);
    e.start(0, /*wait_timeout_us=*/100000, 40000);
    run_until(e, hal, 300000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::WaitTimeout, e.progress().abort_error);
    bool all_off_called = false;
    for (auto& c : hal.calls) {
        if (c.what == "all_off") all_off_called = true;
    }
    TEST_ASSERT_TRUE(all_off_called);
    TEST_ASSERT_TRUE(saw(hal, "stop_motion"));  // E4: failure stops motion too
}

// Rolling shutter: readout_overlap_safe=0 defers PREP(k+1) until the camera is done
// reading out — no motion during its readout.
void test_no_overlap_when_readout_unsafe(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 2;
    l.dz = 0;
    l.z_settle_us = 0;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    ch[1].filter_wheel = 3;
    ch[1].filter_target = 2;
    SeqCameraConfig cams[1] = {cam_level()};  // readout 20000
    cams[0].readout_overlap_safe = 0;
    e.load(l, ch, cams, 1);
    e.start(0, 5000000, 40000);
    run_until(e, hal, 2000000);
    uint32_t end0 = hal.plans[0].t_deassert_us;
    uint32_t t_move = 0;
    for (auto& c : hal.calls) {
        if (c.what == "move" && c.a == 3) t_move = c.t_us;
    }
    TEST_ASSERT_TRUE(t_move >= end0 + 20000);  // move waited out the readout
}

void test_cancel_finishes_current_exposure_then_stops(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 10;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    e.start(0, 5000000, 40000);
    // run until mid-exposure of frame 2, then cancel:
    while (e.progress().frames_fired < 2) {
        hal.now_us += 100;
        e.tick(hal.now_us);
    }
    uint32_t t_cancel = hal.now_us;
    e.cancel();
    run_until(e, hal, t_cancel + 2000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT32(2, e.progress().frames_fired);  // no frame 3
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::Canceled, e.progress().abort_error);
    // exposure 2's plan was never truncated: its deassert time stands as scheduled
    TEST_ASSERT_TRUE(hal.plans[1].t_deassert_us > t_cancel);
    // return_to_start honored: the last thing the run did is the piezo returning to 40000
    TEST_ASSERT_EQUAL_STRING("dac", last_before_run_ended(hal).what.c_str());
    TEST_ASSERT_EQUAL_UINT16(40000, (uint16_t)last_before_run_ended(hal).b);
}

void test_min_trigger_period_enforced(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 3;
    l.n_channels = 1;
    l.dz = 0;
    l.z_settle_us = 0;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    cams[0].readout_time_us = 0;
    cams[0].min_trigger_period_us = 50000;
    e.load(l, ch, cams, 1);
    e.start(0, 5000000, 40000);
    run_until(e, hal, 1000000);
    TEST_ASSERT_EQUAL(3, (int)hal.plans.size());
    for (int i = 1; i < 3; i++)
        TEST_ASSERT_TRUE(hal.plans[i].t_assert_us - hal.plans[i - 1].t_assert_us >= 50000);
}

// A camera's readout and minimum trigger period outlive the run: a one-frame run is Done at its
// exposure end, and the host's next SEQ_RUN (the next channel of the same FOV) can land while the
// camera is still reading out. Its first frame waits like any other frame would.
void test_camera_cooldown_carries_over_to_the_next_run(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    l.z_settle_us = 0;
    l.return_to_start = 0;
    SeqChannel ch[1] = {good_channel()};      // exposure 10000
    SeqCameraConfig cams[1] = {cam_level()};  // strobe 500, readout 20000
    cams[0].min_trigger_period_us = 60000;
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 40000));
    run_until(e, hal, 20000);  // past the exposure end (10500): Done, the readout still under way
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 40000));
    run_until(e, hal, 200000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL(2, (int)hal.plans.size());
    // No trigger before the readout is done, and none inside the minimum trigger period.
    TEST_ASSERT_TRUE(hal.plans[1].t_assert_us >= hal.plans[0].t_deassert_us + 20000);
    TEST_ASSERT_TRUE(hal.plans[1].t_assert_us >= hal.plans[0].t_assert_us + 60000);
}

// Camera deadlines are retired as soon as they pass. Left standing, one goes stale: the wrap-safe
// comparison reads a timestamp more than 2^31 us old as still ahead, and an idle camera would hold
// its channel until WaitTimeout. Validation bounds each duration, not the gap between two uses of
// one camera, which here is three 800 s exposures on the other camera.
void test_a_reached_camera_deadline_is_retired_before_it_can_go_stale(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 2;
    l.n_channels = 4;
    l.z_settle_us = 0;
    l.return_to_start = 0;
    SeqChannel ch[4] = {good_channel(), good_channel(), good_channel(), good_channel()};
    ch[0].exposure_us = 1000;
    ch[0].camera_mask = 0x01;
    for (int i = 1; i < 4; i++) {
        ch[i].exposure_us = 800000000;  // 800 s: inside kMaxDurationUs
        ch[i].camera_mask = 0x02;
    }
    SeqCameraConfig cams[2] = {cam_level(), cam_level()};
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None, (uint8_t)e.load(l, ch, cams, 2).error);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 40000));
    // About 4800 s of virtual time (the clock wraps once): 10 ms ticks keep the test quick.
    for (int i = 0; i < 600000 && e.state() != SeqState::Done && e.state() != SeqState::Failed; i++) {
        hal.now_us += 10000;
        e.tick(hal.now_us);
    }
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT32(8, e.progress().frames_fired);
}

// An abort inside the illumination lead cancels a trigger that never reached the camera: that camera owes
// no readout, so the next run's first exposure goes out at once. A trigger that had fired keeps its cooldown
// (test_camera_cooldown_carries_over_to_the_next_run).
void test_an_abort_before_the_trigger_fires_leaves_no_cooldown(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    l.z_settle_us = 0;
    l.return_to_start = 0;
    SeqChannel ch[1] = {good_channel()};
    ch[0].illum_lead_us = 60000;    // the trigger edge is queued 60 ms ahead
    ch[0].exposure_us = 10000000;   // 10 s: a deadline left standing would outlast the 5 s wait timeout
    SeqCameraConfig cams[1] = {cam_level()};
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None, (uint8_t)e.load(l, ch, cams, 1).error);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 40000));
    run_until(e, hal, 1000);  // the exposure is scheduled, its edge 60 ms away
    TEST_ASSERT_EQUAL(1, (int)hal.plans.size());
    e.abort(SeqError::HostAbort, hal.now_us);  // all_off() cancels the queued edge
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    const uint32_t restart = hal.now_us;
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 40000));
    run_until(e, hal, restart + 5000);
    TEST_ASSERT_EQUAL(2, (int)hal.plans.size());  // not held until the cancelled exposure "ends"
    TEST_ASSERT_TRUE((uint32_t)(hal.plans[1].t_assert_us - restart) <= 60000 + 1000);
}

// Whole-run invariants over a mixed program (property-style, deterministic inputs).
void test_run_invariants(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 5;
    l.n_channels = 3;
    l.z_settle_us = 1000;
    SeqChannel ch[3] = {good_channel(), good_channel(), good_channel()};
    ch[1].filter_wheel = 3;
    ch[1].filter_target = 2;
    ch[2].filter_wheel = 3;
    ch[2].filter_target = 4;
    hal.move_duration_us[3] = 7000;
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    e.start(0, 5000000, 40000);
    run_until(e, hal, 10000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT32(15, e.progress().frames_fired);  // Nz × Nch
    // Invariant 1: exposures never overlap each other.
    for (size_t i = 1; i < hal.plans.size(); i++)
        TEST_ASSERT_TRUE(hal.plans[i].t_assert_us >= hal.plans[i - 1].t_deassert_us);
    // Invariant 2: no motion/DAC command lands inside any exposure window.
    for (auto& c : hal.calls) {
        if (c.what != "move" && c.what != "dac") continue;
        for (auto& p : hal.plans) {
            TEST_ASSERT_FALSE(c.t_us > p.t_assert_us && c.t_us < p.t_deassert_us);
        }
    }
}

// E7: the wheel target is absolute microsteps supplied by the host (slot->ustep mapping is
// host-side); a u8 slot index cannot carry it.
void test_filter_target_is_passed_as_absolute_usteps(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    ch[0].filter_wheel = 3;
    ch[0].filter_target = 123456;
    SeqCameraConfig cams[1] = {cam_level()};
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None, (uint8_t)e.load(l, ch, cams, 1).error);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 40000));
    bool saw_move = false;
    for (size_t i = 0; i < hal.calls.size(); i++)
        if (hal.calls[i].what == "move" && hal.calls[i].a == 3) {
            TEST_ASSERT_EQUAL_INT32(123456, (int32_t)hal.calls[i].b);
            saw_move = true;
        }
    TEST_ASSERT_TRUE(saw_move);
}

// S10: upload once per acquisition, run once per FOV with that FOV's piezo start.
void test_loaded_program_runs_again_with_a_new_stack_start(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    TEST_ASSERT_FALSE(e.start(hal.now_us, 5000000, 40000));  // nothing loaded
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None, (uint8_t)e.load(l, ch, cams, 1).error);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 40000));
    TEST_ASSERT_TRUE(e.running());
    TEST_ASSERT_FALSE(e.start(hal.now_us, 5000000, 40000));  // already running
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::Busy, (uint8_t)e.load(l, ch, cams, 1).error);
    run_until(e, hal, 2000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_FALSE(e.running());
    size_t n_before = hal.calls.size();
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 41000));  // from Done, no reload
    TEST_ASSERT_EQUAL_STRING("dac", hal.calls[n_before].what.c_str());
    TEST_ASSERT_EQUAL(41000, (int)hal.calls[n_before].b);
    run_until(e, hal, 4000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT32(1, e.progress().frames_fired);
}

// A failed FOV must not poison the next one: the host retries or moves on and runs again.
void test_program_runs_again_after_a_failed_run(void) {
    FakeHal hal;
    hal.ready_lines[0] = false;  // camera never ready -> WAIT timeout
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    cams[0].ready_line = 0;
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, /*wait_timeout_us=*/100000, 40000));
    run_until(e, hal, 300000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::WaitTimeout, e.progress().abort_error);
    hal.ready_lines[0] = true;
    TEST_ASSERT_TRUE(e.start(hal.now_us, 100000, 40000));
    TEST_ASSERT_TRUE(e.running());  // not the stale Failed from the previous run
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None, e.progress().abort_error);
    run_until(e, hal, 600000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT32(1, e.progress().frames_fired);
}

// E1: micros() wraps every 71.6 min. A stack straddling the wrap must neither skip a wait
// nor time out falsely.
void test_timer_wrap_keeps_settle_readout_and_timeout_correct(void) {
    FakeHal hal;
    const uint32_t t0 = 0xFFFFF000u;  // 4096 us before the wrap
    hal.now_us = t0;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 3;
    l.n_channels = 1;
    l.z_settle_us = 3000;
    SeqChannel ch[1] = {good_channel()};      // exposure 10000
    SeqCameraConfig cams[1] = {cam_level()};  // strobe 500, readout 20000
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None, (uint8_t)e.load(l, ch, cams, 1).error);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 40000));
    run_for(e, hal, 200000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL(3, (int)hal.plans.size());
    TEST_ASSERT_TRUE((uint32_t)(hal.plans[0].t_assert_us - t0) >= 3000);  // settle honoured
    for (size_t i = 0; i + 1 < hal.plans.size(); i++)  // strobe + exposure + readout
        TEST_ASSERT_TRUE((uint32_t)(hal.plans[i + 1].t_assert_us - hal.plans[i].t_assert_us) >= 30500);
}

// The WAIT deadline itself may land beyond the wrap: it must not fire early.
void test_wait_deadline_beyond_the_wrap_does_not_fire_early(void) {
    FakeHal hal;
    hal.now_us = 0xFFFFF000u;
    hal.ready_lines[0] = false;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    cams[0].ready_line = 0;
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, /*wait_timeout_us=*/100000, 40000));  // deadline wraps
    run_for(e, hal, 50000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::WaitHw, (uint8_t)e.state());  // still waiting
    run_for(e, hal, 60000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::WaitTimeout, e.progress().abort_error);
}

void test_durations_beyond_the_wrap_safe_range_are_rejected(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    ch[0].exposure_us = kMaxDurationUs + 1;
    SeqCameraConfig cams[1] = {cam_level()};
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::BadExposure, (uint8_t)e.load(l, ch, cams, 1).error);
    ch[0].exposure_us = 10000;
    l.z_settle_us = kMaxDurationUs + 1;
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::BadDuration, (uint8_t)e.load(l, ch, cams, 1).error);
    l.z_settle_us = 2000;
    cams[0].readout_time_us = kMaxDurationUs + 1;
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::BadDuration, (uint8_t)e.load(l, ch, cams, 1).error);
    cams[0].readout_time_us = 20000;
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None, (uint8_t)e.load(l, ch, cams, 1).error);
}

// E2: the piezo target is a u16 DAC code; an unchecked cast wraps and slams the piezo to the
// opposite end of its travel.
void test_stack_leaving_the_piezo_range_fails_before_anything_moves(void) {
    SeqCameraConfig cams[1] = {cam_level()};
    SeqChannel ch[1] = {good_channel()};
    SeqLoop l = good_loop();  // dz 120, 10 layers -> span +1080
    l.n_channels = 1;
    const int32_t starts[3] = {65000, 64456, -1};  // overflows; 64456+1080 = 65536; below zero
    for (int i = 0; i < 3; i++) {
        FakeHal hal;
        SeqEngine e(hal);
        TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None, (uint8_t)e.load(l, ch, cams, 1).error);
        TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, starts[i]));
        TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
        TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::StackOutOfRange, e.progress().abort_error);
        for (size_t k = 0; k < hal.calls.size(); k++) {
            TEST_ASSERT_TRUE(hal.calls[k].what != "dac");
            TEST_ASSERT_TRUE(hal.calls[k].what != "move");
            TEST_ASSERT_TRUE(hal.calls[k].what != "expose");
        }
    }
    FakeHal hal;  // exactly at the top is fine: 64455 + 1080 = 65535
    SeqEngine e(hal);
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 64455));
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::WaitHw, (uint8_t)e.state());
}

// A per-channel z offset can push an otherwise valid stack out of range; a negative dz
// stack is checked at its far end too. The failing channel is reported.
void test_stack_range_accounts_for_channel_offsets_and_negative_dz(void) {
    SeqCameraConfig cams[1] = {cam_level()};
    SeqChannel ch[2] = {good_channel(), good_channel()};
    ch[1].z_offset = 600;
    SeqLoop l = good_loop();
    l.n_channels = 2;
    {
        FakeHal hal;
        SeqEngine e(hal);
        e.load(l, ch, cams, 1);
        TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 64000));  // 64000+1080+600 > 65535
        TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::StackOutOfRange, e.progress().abort_error);
        TEST_ASSERT_EQUAL_UINT8(1, e.progress().abort_detail);  // channel 1
    }
    {
        FakeHal hal;
        SeqEngine e(hal);
        l.dz = -120;
        ch[1].z_offset = 0;
        e.load(l, ch, cams, 1);
        TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000));  // 1000 - 1080 < 0
        TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::StackOutOfRange, e.progress().abort_error);
    }
}

// --- A stepper stack is checked against the travel limits the HAL answers for its axis ---------

// Z stepper, 5 layers x 16 usteps (a span of 64), two channels, no return move.
static SeqLoop stepper_loop() {
    SeqLoop l = good_loop();
    l.stack_axis_type = (uint8_t)StackAxisType::Stepper;
    l.stack_axis_id = 2;  // Z
    l.dz = 16;
    l.n_layers = 5;
    l.return_to_start = 0;
    l.n_channels = 2;
    return l;
}

void test_a_stepper_stack_one_ustep_past_the_high_limit_is_refused_before_anything_moves(void) {
    FakeHal hal;
    SeqEngine e(hal);
    hal.axis_hi[2] = 1064;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    ch[1].z_offset = 1;  // from 1000: channel 0 ends at 1064, channel 1 at 1065
    SeqCameraConfig cams[1] = {cam_level()};
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None, (uint8_t)e.load(stepper_loop(), ch, cams, 1).error);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000));
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::StackOutOfRange, e.progress().abort_error);
    TEST_ASSERT_EQUAL_UINT8(1, e.progress().abort_detail);  // the offending channel
    TEST_ASSERT_FALSE(saw(hal, "move"));
    TEST_ASSERT_FALSE(saw(hal, "expose"));
}

void test_the_same_stepper_stack_one_ustep_lower_runs(void) {
    FakeHal hal;
    SeqEngine e(hal);
    hal.axis_hi[2] = 1064;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    ch[1].z_offset = 1;  // from 999: channel 1 ends exactly on the limit
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(stepper_loop(), ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 999));
    run_until(e, hal, 2000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT32(10, e.progress().frames_fired);
}

// The start is the first plane and, with return_to_start, the return destination.
void test_a_stepper_start_below_the_low_limit_names_the_start(void) {
    FakeHal hal;
    SeqEngine e(hal);
    hal.axis_lo[2] = 1001;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(stepper_loop(), ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000));
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::StackOutOfRange, e.progress().abort_error);
    TEST_ASSERT_EQUAL_UINT8(0xFF, e.progress().abort_detail);
    TEST_ASSERT_FALSE(saw(hal, "move"));
}

void test_a_downward_stepper_stack_is_checked_against_the_low_limit(void) {
    FakeHal hal;
    SeqEngine e(hal);
    hal.axis_lo[2] = 1000 - 63;  // the last plane is 1000 - 64
    SeqLoop l = stepper_loop();
    l.dz = -16;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000));
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::StackOutOfRange, e.progress().abort_error);
    TEST_ASSERT_EQUAL_UINT8(0, e.progress().abort_detail);
    TEST_ASSERT_FALSE(saw(hal, "move"));
}

// The check is done in 64 bits: a span that leaves int32 is refused, not wrapped into range.
void test_the_stepper_range_check_cannot_overflow(void) {
    FakeHal hal;  // limits left at the whole int32 range
    SeqEngine e(hal);
    SeqLoop l = stepper_loop();
    l.dz = 1000;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, INT32_MAX - 10));
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::StackOutOfRange, e.progress().abort_error);
    TEST_ASSERT_FALSE(saw(hal, "move"));
}

// SEQ_RUN with a channel selector visits that channel's planes only, on a stepper too.
void test_on_a_stepper_only_the_selected_channel_is_range_checked(void) {
    SeqChannel ch[2] = {good_channel(), good_channel()};
    ch[1].z_offset = 1;  // from 1000: channel 1 would end one ustep past the limit
    SeqCameraConfig cams[1] = {cam_level()};
    {
        FakeHal hal;
        SeqEngine e(hal);
        hal.axis_hi[2] = 1064;
        e.load(stepper_loop(), ch, cams, 1);
        TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000, 0));
        run_until(e, hal, 2000000);
        TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
        TEST_ASSERT_EQUAL_UINT32(5, e.progress().frames_fired);
    }
    {
        FakeHal hal;
        SeqEngine e(hal);
        hal.axis_hi[2] = 1064;
        e.load(stepper_loop(), ch, cams, 1);
        TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000, 1));
        TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
        TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::StackOutOfRange, e.progress().abort_error);
        TEST_ASSERT_EQUAL_UINT8(1, e.progress().abort_detail);
        TEST_ASSERT_FALSE(saw(hal, "move"));
    }
}

// start + layer * dz is in range for every layer here, but 2 * INT32_MAX is not an int32: the
// target is computed in 64 bits and narrowed once the range check has proven it fits.
void test_stack_targets_are_computed_without_int32_overflow(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = stepper_loop();
    l.dz = INT32_MAX;
    l.n_layers = 3;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, INT32_MIN));
    run_until(e, hal, 2000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    std::vector<long> targets;
    for (size_t i = 0; i < hal.calls.size(); i++)
        if (hal.calls[i].what == "move") targets.push_back(hal.calls[i].b);
    TEST_ASSERT_EQUAL(3, (int)targets.size());
    TEST_ASSERT_EQUAL_INT32(INT32_MIN, (int32_t)targets[0]);
    TEST_ASSERT_EQUAL_INT32(-1, (int32_t)targets[1]);
    TEST_ASSERT_EQUAL_INT32(INT32_MAX - 1, (int32_t)targets[2]);
}

// E4: an interlock / watchdog abort must go THROUGH the engine (so the run fails visibly
// instead of silently producing dark frames), and any failure stops motion too.
void test_abort_turns_everything_off_and_stops_motion(void) {
    FakeHal hal;
    SeqEngine e(hal);
    e.abort(SeqError::InterlockOpen, hal.now_us);  // idle: no-op
    TEST_ASSERT_EQUAL(0, (int)hal.calls.size());
    SeqLoop l = good_loop();
    l.stack_axis_type = (uint8_t)StackAxisType::Stepper;
    l.stack_axis_id = 2;
    l.n_channels = 1;
    hal.move_duration_us[2] = 50000;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000));
    run_for(e, hal, 5000);  // mid-move
    e.abort(SeqError::InterlockOpen, hal.now_us);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::InterlockOpen, e.progress().abort_error);
    TEST_ASSERT_TRUE(saw(hal, "all_off"));
    TEST_ASSERT_TRUE(saw(hal, "stop_motion"));
    size_t n = hal.calls.size();
    e.abort(SeqError::HostAbort, hal.now_us);  // already terminal: no second shutdown, error preserved
    TEST_ASSERT_EQUAL((int)n, (int)hal.calls.size());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::InterlockOpen, e.progress().abort_error);
}

// An abort mid-exposure must not leave the run "Exposing": it is terminal immediately.
void test_abort_during_exposure_is_terminal_immediately(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_channels = 1;
    l.z_settle_us = 1000;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    e.start(hal.now_us, 5000000, 40000);
    for (int i = 0; i < 1000 && e.state() != SeqState::Exposing; i++) run_for(e, hal, 100);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Exposing, (uint8_t)e.state());
    e.abort(SeqError::HostAbort, hal.now_us);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    run_for(e, hal, 100000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT32(1, e.progress().frames_fired);  // nothing fired after the abort
}

// E3: the host starts the next XY move on Done — the stack axis must be back first.
void test_done_waits_for_the_stepper_return_move(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.stack_axis_type = (uint8_t)StackAxisType::Stepper;
    l.stack_axis_id = 2;
    l.n_layers = 2;
    l.n_channels = 1;
    l.z_settle_us = 2000;
    hal.move_duration_us[2] = 5000;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000));
    for (int i = 0; i < 20000 && e.state() != SeqState::Returning; i++) run_for(e, hal, 100);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Returning, (uint8_t)e.state());
    TEST_ASSERT_TRUE(e.running());
    TEST_ASSERT_EQUAL_UINT32(2, e.progress().frames_fired);
    const uint32_t t_ret = hal.now_us;
    for (int i = 0; i < 20000 && e.state() == SeqState::Returning; i++) run_for(e, hal, 100);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_TRUE(hal.now_us - t_ret >= 5000 + 2000);  // move + settle
}

void test_done_waits_for_the_piezo_return_settle(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 2;
    l.n_channels = 1;
    l.z_settle_us = 4000;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    e.start(hal.now_us, 5000000, 40000);
    for (int i = 0; i < 20000 && e.state() != SeqState::Returning; i++) run_for(e, hal, 100);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Returning, (uint8_t)e.state());
    const uint32_t t_ret = hal.now_us;
    for (int i = 0; i < 20000 && e.state() == SeqState::Returning; i++) run_for(e, hal, 100);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_TRUE(hal.now_us - t_ret >= 4000);
    TEST_ASSERT_EQUAL_STRING("dac", last_before_run_ended(hal).what.c_str());  // the return write
    TEST_ASSERT_EQUAL(40000, (int)last_before_run_ended(hal).b);
}

// Without return_to_start there is nothing to wait for.
void test_no_return_means_done_at_the_last_exposure_end(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    l.return_to_start = 0;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    e.start(hal.now_us, 5000000, 40000);
    bool saw_returning = false;
    for (int i = 0; i < 20000 && e.state() != SeqState::Done; i++) {
        run_for(e, hal, 100);
        if (e.state() == SeqState::Returning) saw_returning = true;
    }
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_FALSE(saw_returning);
}

// A return move that never completes must not hang the host forever.
void test_return_move_that_never_completes_times_out(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.stack_axis_type = (uint8_t)StackAxisType::Stepper;
    l.stack_axis_id = 2;
    l.n_layers = 1;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    e.start(hal.now_us, /*wait_timeout_us=*/200000, 1000);
    for (int i = 0; i < 20000 && e.state() != SeqState::Returning; i++) run_for(e, hal, 100);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Returning, (uint8_t)e.state());
    hal.move_done_at_us[2] = hal.now_us + 10000000;  // stalled
    hal.moving[2] = true;
    run_for(e, hal, 300000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::WaitTimeout, e.progress().abort_error);
    TEST_ASSERT_EQUAL_UINT8(2, e.progress().abort_detail);  // the stack axis
}

// E6: a cancel during WAIT must not fire another frame, nor wait out a stuck ready line.
void test_cancel_during_wait_fires_nothing_more(void) {
    FakeHal hal;
    hal.ready_lines[0] = false;  // camera never becomes ready
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_channels = 1;
    l.z_settle_us = 1000;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    cams[0].ready_line = 0;
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 40000));
    run_for(e, hal, 10000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::WaitHw, (uint8_t)e.state());
    e.cancel();
    run_for(e, hal, 5000);  // far less than the 5 s WAIT timeout
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::Canceled, e.progress().abort_error);
    TEST_ASSERT_EQUAL_UINT32(0, e.progress().frames_fired);
    TEST_ASSERT_FALSE(saw(hal, "expose"));
    TEST_ASSERT_EQUAL_STRING("dac", last_before_run_ended(hal).what.c_str());  // piezo returned to start
    TEST_ASSERT_EQUAL(40000, (int)last_before_run_ended(hal).b);
}

// --- The engine reports the end of every run it accepted, exactly once (SeqHal::run_ended) ------

// A one-channel stepper stack on Z: 3 layers x 16 usteps.
static SeqLoop z_stack(uint8_t return_to_start) {
    SeqLoop l = stepper_loop();
    l.n_layers = 3;
    l.n_channels = 1;
    l.return_to_start = return_to_start;
    return l;
}

void test_run_ended_is_reported_once_when_a_run_reaches_done(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(z_stack(0), ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000));
    bool saw_wait = false, saw_exposing = false;
    for (int i = 0; i < 20000 && e.state() != SeqState::Done; i++) {
        if (e.state() == SeqState::WaitHw) saw_wait = true;
        if (e.state() == SeqState::Exposing) saw_exposing = true;
        TEST_ASSERT_EQUAL_INT(0, count(hal, "run_ended"));  // never while the run is on
        run_for(e, hal, 100);
    }
    TEST_ASSERT_TRUE(saw_wait);
    TEST_ASSERT_TRUE(saw_exposing);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_INT(1, count(hal, "run_ended"));
    run_for(e, hal, 1000000);  // idle ticks after the run add none
    TEST_ASSERT_EQUAL_INT(1, count(hal, "run_ended"));
}

// With return_to_start the run is over when the stack axis is back, not when the move is commanded.
void test_run_ended_waits_for_the_return_move(void) {
    FakeHal hal;
    SeqEngine e(hal);
    hal.move_duration_us[2] = 5000;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(z_stack(1), ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000));
    for (int i = 0; i < 20000 && e.state() != SeqState::Returning; i++) run_for(e, hal, 100);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Returning, (uint8_t)e.state());
    for (int i = 0; i < 20000 && e.state() == SeqState::Returning; i++) {
        TEST_ASSERT_EQUAL_INT(0, count(hal, "run_ended"));
        run_for(e, hal, 100);
    }
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_INT(1, count(hal, "run_ended"));
}

// A failure stops the motors first: whoever takes the axis back reads the target it stopped on.
void test_run_ended_follows_stop_motion_on_a_refused_move(void) {
    FakeHal hal;
    SeqEngine e(hal);
    hal.fail_next_move = true;  // the first plane's move is rejected
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(z_stack(0), ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000));
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::MoveFailed, e.progress().abort_error);
    TEST_ASSERT_EQUAL_INT(1, count(hal, "run_ended"));
    TEST_ASSERT_TRUE(index_of(hal, "stop_motion") >= 0);
    TEST_ASSERT_TRUE(index_of(hal, "stop_motion") < index_of(hal, "run_ended"));
}

void test_run_ended_is_reported_once_on_a_wait_timeout(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    cams[0].ready_line = 0;
    hal.ready_lines[0] = false;  // never ready
    e.load(l, ch, cams, 1);
    e.start(0, /*wait_timeout_us=*/100000, 40000);
    run_until(e, hal, 300000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::WaitTimeout, e.progress().abort_error);
    TEST_ASSERT_EQUAL_INT(1, count(hal, "run_ended"));
}

void test_run_ended_is_reported_once_on_an_abort(void) {
    FakeHal hal;
    SeqEngine e(hal);
    hal.move_duration_us[2] = 50000;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(z_stack(0), ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000));
    run_for(e, hal, 5000);  // mid-move
    TEST_ASSERT_EQUAL_INT(0, count(hal, "run_ended"));
    e.abort(SeqError::HostAbort, hal.now_us);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_INT(1, count(hal, "run_ended"));
    TEST_ASSERT_TRUE(index_of(hal, "stop_motion") < index_of(hal, "run_ended"));
    e.abort(SeqError::HostAbort, hal.now_us);  // already terminal
    run_for(e, hal, 100000);
    TEST_ASSERT_EQUAL_INT(1, count(hal, "run_ended"));
}

void test_run_ended_is_reported_once_on_a_cancel(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();  // piezo, with the return write
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    e.start(0, 5000000, 40000);
    while (e.progress().frames_fired < 2) run_for(e, hal, 100);
    e.cancel();
    run_for(e, hal, 2000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::Canceled, e.progress().abort_error);
    TEST_ASSERT_EQUAL_INT(1, count(hal, "run_ended"));
}

// A run the engine accepted and refused before its first move still ended: one report, nothing moved.
void test_a_run_refused_at_start_reports_run_ended_and_moves_nothing(void) {
    FakeHal hal;
    SeqEngine e(hal);
    hal.axis_hi[2] = 1031;  // the last plane is 1032
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(z_stack(0), ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000));
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::StackOutOfRange, e.progress().abort_error);
    TEST_ASSERT_EQUAL_INT(1, count(hal, "run_ended"));
    TEST_ASSERT_FALSE(saw(hal, "move"));
}

void test_each_run_of_a_program_reports_run_ended_once(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(z_stack(0), ch, cams, 1);
    for (int run = 1; run <= 2; run++) {
        TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000 * run));
        for (int i = 0; i < 20000 && e.state() != SeqState::Done; i++) run_for(e, hal, 100);
        TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
        TEST_ASSERT_EQUAL_INT(run, count(hal, "run_ended"));
    }
}

void test_loading_and_idle_ticks_report_no_run_ended(void) {
    FakeHal hal;
    SeqEngine e(hal);
    run_for(e, hal, 100000);  // nothing loaded
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(z_stack(0), ch, cams, 1);
    run_for(e, hal, 100000);  // loaded, never started
    e.abort(SeqError::HostAbort, hal.now_us);  // nothing to abort
    TEST_ASSERT_EQUAL_INT(0, count(hal, "run_ended"));
}

void test_a_rejected_return_move_reports_run_ended_once_after_the_stop(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(z_stack(1), ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000));
    while (e.progress().frames_fired < 3) run_for(e, hal, 100);  // the last plane is exposing
    hal.fail_next_move = true;                                   // the return move is the next one
    run_for(e, hal, 1000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::MoveFailed, e.progress().abort_error);
    TEST_ASSERT_EQUAL_INT(1, count(hal, "run_ended"));
    TEST_ASSERT_TRUE(index_of(hal, "stop_motion") < index_of(hal, "run_ended"));
}

void test_a_return_move_that_never_completes_reports_run_ended_once(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(z_stack(1), ch, cams, 1);
    e.start(hal.now_us, /*wait_timeout_us=*/200000, 1000);
    for (int i = 0; i < 20000 && e.state() != SeqState::Returning; i++) run_for(e, hal, 100);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Returning, (uint8_t)e.state());
    hal.move_done_at_us[2] = hal.now_us + 10000000;  // stalled
    hal.moving[2] = true;
    run_for(e, hal, 300000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::WaitTimeout, e.progress().abort_error);
    TEST_ASSERT_EQUAL_INT(1, count(hal, "run_ended"));
    TEST_ASSERT_TRUE(index_of(hal, "stop_motion") < index_of(hal, "run_ended"));
}

// --- A cancel while a stepper stack axis is still moving ----------------------------------------
// The run ends only when the axis is in position, so no sequencer move is in flight when the
// axis is handed back (run_ended). A piezo or a camera that is not ready is not waited for.

void test_a_cancel_during_a_stepper_move_ends_only_when_the_axis_is_in_position(void) {
    FakeHal hal;
    SeqEngine e(hal);
    hal.move_duration_us[2] = 50000;
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(z_stack(0), ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000));
    run_until(e, hal, 10000);
    e.cancel();
    run_until(e, hal, 30000);  // still moving
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::WaitHw, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_INT(0, count(hal, "run_ended"));
    run_until(e, hal, 60000);  // arrived at 50 ms
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::Canceled, e.progress().abort_error);
    TEST_ASSERT_EQUAL_UINT32(0, e.progress().frames_fired);
    TEST_ASSERT_FALSE(saw(hal, "expose"));
    TEST_ASSERT_FALSE(saw(hal, "stop_motion"));
    TEST_ASSERT_EQUAL_INT(1, count(hal, "run_ended"));
}

void test_a_cancel_during_a_stepper_move_then_returns_when_asked(void) {
    FakeHal hal;
    SeqEngine e(hal);
    hal.move_duration_us[2] = 50000;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    ch[0].z_offset = 5;  // the first plane is 1005, the return target 1000
    SeqCameraConfig cams[1] = {cam_level()};
    SeqLoop l = z_stack(1);
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 1000));
    run_until(e, hal, 10000);
    e.cancel();
    run_until(e, hal, 30000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::WaitHw, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_INT(1, count(hal, "move"));  // the return move is not commanded over the first
    run_until(e, hal, 60000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Returning, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_INT(2, count(hal, "move"));
    TEST_ASSERT_EQUAL_INT32(1000, (int32_t)hal.calls.back().b);
    TEST_ASSERT_EQUAL_INT(0, count(hal, "run_ended"));
    run_until(e, hal, 200000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::Canceled, e.progress().abort_error);
    TEST_ASSERT_EQUAL_INT(1, count(hal, "run_ended"));
}

void test_a_cancel_during_a_stepper_move_that_never_ends_times_out(void) {
    FakeHal hal;
    SeqEngine e(hal);
    hal.move_duration_us[2] = 10000000;  // stalled
    SeqChannel ch[1] = {good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(z_stack(0), ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, /*wait_timeout_us=*/200000, 1000));
    run_until(e, hal, 10000);
    e.cancel();
    run_until(e, hal, 300000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Failed, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::WaitTimeout, e.progress().abort_error);
    TEST_ASSERT_EQUAL_UINT8(2, e.progress().abort_detail);  // the stack axis, as in Returning
    TEST_ASSERT_TRUE(saw(hal, "stop_motion"));
    TEST_ASSERT_EQUAL_INT(1, count(hal, "run_ended"));
}

// E5: brightfield (LED matrix) then fluorescence — the matrix must be dark for the laser frame.
void test_led_matrix_is_turned_off_for_a_following_ttl_channel(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 2;
    l.return_to_start = 0;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    ch[0].led_pattern = 3;
    ch[0].illum_ttl_mask = 0;
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 40000));
    run_for(e, hal, 200000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    int led_off_at = -1, second_expose_at = -1, exposes = 0;
    for (size_t i = 0; i < hal.calls.size(); i++) {
        if (hal.calls[i].what == "led" && hal.calls[i].a == kNone) led_off_at = (int)i;
        if (hal.calls[i].what == "expose" && ++exposes == 2) second_expose_at = (int)i;
    }
    TEST_ASSERT_TRUE(led_off_at >= 0);
    TEST_ASSERT_TRUE(second_expose_at >= 0);
    TEST_ASSERT_TRUE(led_off_at < second_expose_at);
}

void test_led_matrix_is_off_when_the_run_ends(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 1;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    ch[0].led_pattern = 3;
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    e.start(hal.now_us, 5000000, 40000);
    run_for(e, hal, 200000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    long last_led = -1;
    for (size_t i = 0; i < hal.calls.size(); i++)
        if (hal.calls[i].what == "led") last_led = hal.calls[i].a;
    TEST_ASSERT_EQUAL(kNone, (int)last_led);
}

// A fluorescence-only program must never touch the LED matrix (FastLED is slow).
void test_ttl_only_program_never_touches_the_led_matrix(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.n_layers = 2;
    l.n_channels = 2;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    SeqCameraConfig cams[1] = {cam_level()};
    e.load(l, ch, cams, 1);
    e.start(hal.now_us, 5000000, 40000);
    run_for(e, hal, 400000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_FALSE(saw(hal, "led"));
}

// None stack axis: a flat program. Nothing moves, the stack_start is ignored (even a value no
// piezo could reach), and z_settle_us is honoured once as the wait before the first exposure (a
// laser-AF move may have just happened on the host's side; the host sends 0 without a piezo).
void test_none_axis_program_fires_without_touching_any_axis(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.stack_axis_type = (uint8_t)StackAxisType::None;
    l.stack_axis_id = kNone;
    l.dz = 0;
    l.n_layers = 1;
    l.z_settle_us = 50000;
    l.return_to_start = 0;
    l.n_channels = 2;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    ch[0].intensity_dac = ch[1].intensity_dac = kNone;  // no intensity pre-arm: a dac call could only be the stack's
    SeqCameraConfig cams[1] = {cam_level()};
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None, (uint8_t)e.load(l, ch, cams, 1).error);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, /*stack_start outside any piezo range=*/70000));
    run_until(e, hal, 2000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT32(2, e.progress().frames_fired);
    TEST_ASSERT_FALSE(saw(hal, "dac"));
    TEST_ASSERT_FALSE(saw(hal, "move"));
    TEST_ASSERT_EQUAL(2, (int)hal.plans.size());
    TEST_ASSERT_TRUE(hal.plans[0].t_assert_us >= 50000);  // the settle gates the first exposure...
    TEST_ASSERT_TRUE(hal.plans[0].t_assert_us <= 50200);  // ...and nothing else: no move to wait for (100 us quantum)
    // ...and is re-armed at the next PREP (at the exposure's end) like a piezo program's, so a nonzero
    // z_settle_us would gate every exposure; the host sends 0 for a flat program.
    TEST_ASSERT_TRUE(hal.plans[1].t_assert_us >= hal.plans[0].t_illum_off_us + 50000);
    TEST_ASSERT_TRUE(hal.plans[1].t_assert_us <= hal.plans[0].t_illum_off_us + 50200);
}

// A single-plane Z FIRST acquisition is one such run per channel of ONE flat program (the host's burst
// plans): the selected channel's one exposure, nothing of the others, and still no axis touched.
void test_none_axis_program_runs_one_selected_channel_alone(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.stack_axis_type = (uint8_t)StackAxisType::None;
    l.stack_axis_id = kNone;
    l.dz = 0;
    l.n_layers = 1;
    l.z_settle_us = 0;
    l.return_to_start = 0;
    l.n_channels = 2;
    SeqChannel ch[2] = {good_channel(), good_channel()};
    ch[0].intensity_dac = ch[1].intensity_dac = kNone;  // no intensity pre-arm: a dac call could only be the stack's
    ch[1].exposure_us = 25000;
    SeqCameraConfig cams[1] = {cam_level()};
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None, (uint8_t)e.load(l, ch, cams, 1).error);
    TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, 0, /*channel=*/1));
    run_until(e, hal, 2000000);
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
    TEST_ASSERT_EQUAL_UINT32(1, e.progress().frames_fired);
    TEST_ASSERT_EQUAL_UINT8(1, e.progress().total_channels);
    TEST_ASSERT_EQUAL(1, (int)hal.plans.size());
    TEST_ASSERT_EQUAL_UINT32(25000, hal.plans[0].t_illum_off_us - hal.plans[0].t_illum_on_us);
    TEST_ASSERT_FALSE(saw(hal, "dac"));
    TEST_ASSERT_FALSE(saw(hal, "move"));
}

// The stack_start is ignored for None: a value no axis could reach never refuses the run.
void test_none_axis_program_runs_again_from_any_stack_start(void) {
    FakeHal hal;
    SeqEngine e(hal);
    SeqLoop l = good_loop();
    l.stack_axis_type = (uint8_t)StackAxisType::None;
    l.stack_axis_id = kNone;
    l.dz = 0;
    l.n_layers = 1;
    l.z_settle_us = 0;
    l.return_to_start = 0;
    l.n_channels = 1;
    SeqChannel ch[1] = {good_channel()};
    ch[0].intensity_dac = kNone;  // no intensity pre-arm: a dac call could only be the stack's
    SeqCameraConfig cams[1] = {cam_level()};
    TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqError::None, (uint8_t)e.load(l, ch, cams, 1).error);
    const int32_t starts[2] = {-5, INT32_MAX};
    for (int i = 0; i < 2; i++) {
        const uint32_t t0 = hal.now_us;
        TEST_ASSERT_TRUE(e.start(hal.now_us, 5000000, starts[i]));
        run_until(e, hal, hal.now_us + 1000000);
        TEST_ASSERT_EQUAL_UINT8((uint8_t)SeqState::Done, (uint8_t)e.state());
        TEST_ASSERT_EQUAL_UINT32(1, e.progress().frames_fired);
        TEST_ASSERT_TRUE(hal.plans[i].t_assert_us - t0 <= 200);  // z_settle_us 0: the first tick (100 us quantum)
    }
    TEST_ASSERT_FALSE(saw(hal, "dac"));
    TEST_ASSERT_FALSE(saw(hal, "move"));
}

int main(int, char**) {
    UNITY_BEGIN();
    RUN_TEST(test_single_frame_program_completes);
    RUN_TEST(test_illumination_lead_turns_the_light_on_before_the_exposure);
    RUN_TEST(test_illumination_lead_longer_than_the_strobe_delay_lights_before_the_trigger);
    RUN_TEST(test_illumination_lead_in_edge_mode_delays_the_pulse_with_the_exposure);
    RUN_TEST(test_piezo_step_and_settle_gate_exposure);
    RUN_TEST(test_stepper_settle_gates_exposure);
    RUN_TEST(test_filter_wheel_gates_exposure);
    RUN_TEST(test_model_readiness_spaces_triggers);
    RUN_TEST(test_filter_move_overlaps_readout);
    RUN_TEST(test_z_step_overlaps_readout_between_layers);
    RUN_TEST(test_z_inner_order_and_z_offset);
    RUN_TEST(test_a_selected_channel_runs_alone);
    RUN_TEST(test_run_uses_ttl_follows_the_selected_channel);
    RUN_TEST(test_a_selector_past_the_last_channel_fails_before_any_move);
    RUN_TEST(test_edge_mode_pulse_and_modeled_exposure_end);
    RUN_TEST(test_two_cameras_simultaneous_exposure);
    RUN_TEST(test_ready_line_blocks_until_asserted);
    RUN_TEST(test_ready_line_stuck_at_ready_fails_after_the_first_frame);
    RUN_TEST(test_a_run_after_a_stuck_ready_line_starts_clean);
    RUN_TEST(test_ready_line_that_goes_busy_after_each_trigger_runs_to_done);
    RUN_TEST(test_a_slow_ready_line_gets_time_to_go_busy_before_it_is_called_stuck);
    RUN_TEST(test_wait_timeout_aborts_with_all_off);
    RUN_TEST(test_no_overlap_when_readout_unsafe);
    RUN_TEST(test_cancel_finishes_current_exposure_then_stops);
    RUN_TEST(test_min_trigger_period_enforced);
    RUN_TEST(test_camera_cooldown_carries_over_to_the_next_run);
    RUN_TEST(test_a_reached_camera_deadline_is_retired_before_it_can_go_stale);
    RUN_TEST(test_an_abort_before_the_trigger_fires_leaves_no_cooldown);
    RUN_TEST(test_run_invariants);
    RUN_TEST(test_filter_target_is_passed_as_absolute_usteps);
    RUN_TEST(test_loaded_program_runs_again_with_a_new_stack_start);
    RUN_TEST(test_program_runs_again_after_a_failed_run);
    RUN_TEST(test_timer_wrap_keeps_settle_readout_and_timeout_correct);
    RUN_TEST(test_wait_deadline_beyond_the_wrap_does_not_fire_early);
    RUN_TEST(test_durations_beyond_the_wrap_safe_range_are_rejected);
    RUN_TEST(test_stack_leaving_the_piezo_range_fails_before_anything_moves);
    RUN_TEST(test_stack_range_accounts_for_channel_offsets_and_negative_dz);
    RUN_TEST(test_a_stepper_stack_one_ustep_past_the_high_limit_is_refused_before_anything_moves);
    RUN_TEST(test_the_same_stepper_stack_one_ustep_lower_runs);
    RUN_TEST(test_a_stepper_start_below_the_low_limit_names_the_start);
    RUN_TEST(test_a_downward_stepper_stack_is_checked_against_the_low_limit);
    RUN_TEST(test_the_stepper_range_check_cannot_overflow);
    RUN_TEST(test_on_a_stepper_only_the_selected_channel_is_range_checked);
    RUN_TEST(test_stack_targets_are_computed_without_int32_overflow);
    RUN_TEST(test_abort_turns_everything_off_and_stops_motion);
    RUN_TEST(test_abort_during_exposure_is_terminal_immediately);
    RUN_TEST(test_done_waits_for_the_stepper_return_move);
    RUN_TEST(test_done_waits_for_the_piezo_return_settle);
    RUN_TEST(test_no_return_means_done_at_the_last_exposure_end);
    RUN_TEST(test_return_move_that_never_completes_times_out);
    RUN_TEST(test_cancel_during_wait_fires_nothing_more);
    RUN_TEST(test_run_ended_is_reported_once_when_a_run_reaches_done);
    RUN_TEST(test_run_ended_waits_for_the_return_move);
    RUN_TEST(test_run_ended_follows_stop_motion_on_a_refused_move);
    RUN_TEST(test_run_ended_is_reported_once_on_a_wait_timeout);
    RUN_TEST(test_run_ended_is_reported_once_on_an_abort);
    RUN_TEST(test_run_ended_is_reported_once_on_a_cancel);
    RUN_TEST(test_a_run_refused_at_start_reports_run_ended_and_moves_nothing);
    RUN_TEST(test_each_run_of_a_program_reports_run_ended_once);
    RUN_TEST(test_loading_and_idle_ticks_report_no_run_ended);
    RUN_TEST(test_a_rejected_return_move_reports_run_ended_once_after_the_stop);
    RUN_TEST(test_a_return_move_that_never_completes_reports_run_ended_once);
    RUN_TEST(test_a_cancel_during_a_stepper_move_ends_only_when_the_axis_is_in_position);
    RUN_TEST(test_a_cancel_during_a_stepper_move_then_returns_when_asked);
    RUN_TEST(test_a_cancel_during_a_stepper_move_that_never_ends_times_out);
    RUN_TEST(test_led_matrix_is_turned_off_for_a_following_ttl_channel);
    RUN_TEST(test_led_matrix_is_off_when_the_run_ends);
    RUN_TEST(test_ttl_only_program_never_touches_the_led_matrix);
    RUN_TEST(test_none_axis_program_fires_without_touching_any_axis);
    RUN_TEST(test_none_axis_program_runs_again_from_any_stack_start);
    RUN_TEST(test_none_axis_program_runs_one_selected_channel_alone);
    return UNITY_END();
}
