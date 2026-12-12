#pragma once
#include <stdint.h>

#include "sequencer/seq_hal.h"
#include "sequencer/seq_types.h"

// Sequencer engine — pure C++11 state machine, NO Arduino deps.
// Consumes (program, now_us, HAL inputs); emits HAL commands. Timing semantics are
// specified in AI-docs design §5.2 and enforced by test/test_seq_engine/.
//
// Per acquisition step k (a (layer, channel) pair in the configured order):
//   PREP(k)    launched during step k-1's readout window (or at start for k=0):
//              stack-axis move (TMC or piezo DAC), filter-wheel move, intensity DAC
//              pre-arm, LED pattern — all loop-context SPI happens HERE only.
//   WAIT(k)    stack axis settled ∧ filter in position ∧ all masked cameras ready
//              (ready line or timing model) ∧ min trigger period elapsed.
//   EXPOSE(k)  schedule µs-timestamped trigger + illumination edges via the HAL.
//   at exposure end: advance to k+1, PREP immediately (this IS the readout overlap).

namespace seq {

// Values are wire format (3 bits of the status byte, seq_wire.h) — append only.
enum class SeqState : uint8_t { Idle, Prep, WaitHw, Exposing, Aborting, Done, Failed, Returning };

struct SeqProgress {
    uint16_t layer;
    uint16_t total_layers;
    uint8_t channel;
    uint8_t total_channels;
    uint32_t frames_fired;
    uint8_t abort_error;  // SeqError
    uint8_t abort_detail;
};

class SeqEngine {
   public:
    explicit SeqEngine(SeqHal& hal);
    // Load once per acquisition; rejected with Busy while a sequence is running.
    ValidationResult load(const SeqLoop& loop, const SeqChannel* channels,
                          const SeqCameraConfig* cams, uint8_t n_cameras);
    // Run the loaded program from stack_axis_start (per FOV: usteps, or DAC LSB for a piezo
    // stack; a None program ignores it): every channel, or ONE channel of it (a Z FIRST stack is one
    // such run per channel; a channel index past the program fails the run with BadChannel before
    // anything moves). Returns false when nothing is loaded or a sequence is already running.
    bool start(uint32_t now_us, uint32_t wait_timeout_us, int32_t stack_axis_start,
               uint8_t channel = kAllChannels);
    bool running() const;
    void cancel();  // finish current exposure, then wind down (never truncates)
    // External abort (laser interlock open, serial watchdog, host TURN_OFF_ALL_PORTS):
    // terminal immediately, light off, motion stopped. No-op unless a sequence is running.
    // These must abort THROUGH the engine — cutting the lasers behind its back would let
    // the run complete 'successfully' with dark frames.
    void abort(SeqError e, uint32_t now_us);
    void tick(uint32_t now_us);
    SeqState state() const { return state_; }
    const SeqProgress& progress() const { return progress_; }
    // Whether THIS run lights a TTL (laser) port: the selected channel's mask, or any channel's when
    // every channel runs. Decides whether an open laser interlock concerns the run (seq_bind.cpp):
    // a program's unselected laser channel must not abort a run of its LED-only channel.
    bool run_uses_ttl() const;

   private:
    uint32_t total_steps() const;
    uint8_t run_channels() const { return run_channel_ == kAllChannels ? loop_.n_channels : 1; }
    void step_to_layer_channel(uint32_t k, uint16_t* layer, uint8_t* ch) const;
    int32_t stack_target_for(uint16_t layer, uint8_t ch) const;
    // True when every stack target of the run (and the start itself, which is also the
    // return_to_start target) lies inside the axis range: 0..65535 for a piezo, the travel
    // limits the HAL answers for a stepper. *bad_channel: offending channel, or 0xFF for the
    // start position. A None program has no axis: always true.
    bool stack_range_ok(int32_t start, uint8_t* bad_channel) const;
    void begin_prep(uint32_t k, uint32_t now_us);   // moves + DAC pre-arm + LED
    // Command the stack axis (piezo DAC write or stepper move) and arm the settle gate.
    // Shared by PREP and the return-to-start move. False = move rejected. A None program
    // makes no HAL call and only arms the settle gate, at every PREP like a piezo program (the
    // host sends z_settle_us = 0 for it).
    bool command_stack(int32_t target, uint32_t now_us);
    bool stack_settled(uint32_t now_us);  // in position (stepper) and z_settle_us elapsed
    void finish(uint32_t now_us);         // end of run or cancel: return move, then Done
    bool hw_ready_for(uint32_t k, uint32_t now_us);  // WAIT gate (design §5.2)
    void watch_ready_lines();                        // stuck ready-line check: note every camera seen BUSY
    void retire_camera_timing(uint32_t now_us);      // drop camera deadlines that have passed
    void schedule_exposures(uint32_t k, uint32_t now_us);
    void fail(SeqError e, uint8_t detail, uint32_t now_us);
    // The ONLY place a run becomes terminal (Done or Failed): sets the state and tells the HAL.
    void end_run(SeqState terminal);

    SeqHal& hal_;
    SeqLoop loop_{};
    SeqChannel channels_[kMaxChannels]{};
    SeqCameraConfig cams_[kMaxCameras]{};
    uint8_t n_cameras_ = 0;
    int32_t stack_start_ = 0;
    uint8_t run_channel_ = kAllChannels;  // this run's channel, or every channel
    SeqState state_ = SeqState::Idle;
    SeqProgress progress_{};
    uint32_t step_ = 0;            // current step index k
    uint32_t wait_deadline_us_ = 0;
    uint32_t wait_timeout_us_ = 0;
    uint32_t settle_done_us_ = 0;  // stack-move settle gate
    bool settle_armed_ = false;    // stepper: set on first in-position observation
    uint32_t cur_exposure_end_us_ = 0;
    // Rolling-shutter support: PREP of the next step is deferred until cameras with
    // readout_overlap_safe == 0 finish reading out (no motion during their readout).
    uint32_t overlap_hold_until_us_ = 0;
    bool overlap_hold_valid_ = false;
    // Timestamps carry explicit valid flags: 0 is a legitimate micros() value (it wraps).
    // The camera timing model outlives the run that set it: a camera is still reading out (and its
    // minimum trigger period still running) when a one-frame run reports Done, and the next run's
    // first frame has to wait for it like any other frame. retire_camera_timing() clears each flag
    // once its deadline has passed, every tick, running or idle, so no timestamp gets old enough
    // (2^31 us) for the wrap-safe comparison to read it as still ahead.
    uint32_t last_trigger_us_[kMaxCameras]{};
    bool trigger_valid_[kMaxCameras]{};
    uint32_t readout_done_us_[kMaxCameras]{};
    bool readout_valid_[kMaxCameras]{};
    // Stuck ready-line check. A camera is busy from its exposure until its readout ends, so between
    // two of its triggers the line MUST have been seen busy. A line that reads ready and never
    // went busy is stuck (shorted cable, an output nobody configured): hw_ready_for() reports it
    // here and tick() fails with ReadyLineStuck instead of triggering without waiting.
    bool seen_busy_[kMaxCameras]{};
    bool stuck_watch_[kMaxCameras]{};  // a trigger of THIS run went to the camera: its line owes a busy
    int8_t stuck_ready_cam_ = -1;
    bool cancel_requested_ = false;
    bool loaded_ = false;
    bool led_on_ = false;  // the engine lit the LED matrix and owes it an off
};

}  // namespace seq
