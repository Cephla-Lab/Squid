#include "sequencer/seq_engine.h"

namespace seq {

namespace {
// Wrap-safe "now has reached t" on the 32-bit micros() timebase (wraps every 71.6 min).
// Valid while the two are within 2^31 us, which validate() guarantees by bounding every
// duration to kMaxDurationUs. Never compare engine timestamps with < or >.
inline bool reached(uint32_t now_us, uint32_t t_us) { return (int32_t)(now_us - t_us) >= 0; }
}  // namespace

SeqEngine::SeqEngine(SeqHal& hal) : hal_(hal) {}

bool SeqEngine::running() const {
    return state_ == SeqState::WaitHw || state_ == SeqState::Exposing ||
           state_ == SeqState::Returning;
}

ValidationResult SeqEngine::load(const SeqLoop& loop, const SeqChannel* channels,
                                 const SeqCameraConfig* cams, uint8_t n_cameras) {
    if (running()) return {SeqError::Busy, 0};
    ValidationResult r = validate(loop, channels, cams, n_cameras, 8, 8);
    if (r.error != SeqError::None) return r;
    loop_ = loop;
    n_cameras_ = (n_cameras < kMaxCameras) ? n_cameras : kMaxCameras;
    for (uint8_t i = 0; i < loop.n_channels; i++) channels_[i] = channels[i];
    for (uint8_t i = 0; i < n_cameras_; i++) cams_[i] = cams[i];
    loaded_ = true;
    state_ = SeqState::Idle;
    return r;
}

bool SeqEngine::run_uses_ttl() const {
    if (run_channel_ != kAllChannels)
        return run_channel_ < loop_.n_channels && channels_[run_channel_].illum_ttl_mask != 0;
    for (uint8_t c = 0; c < loop_.n_channels; c++)
        if (channels_[c].illum_ttl_mask) return true;
    return false;
}

uint32_t SeqEngine::total_steps() const {
    return (uint32_t)loop_.n_layers * run_channels();
}

void SeqEngine::step_to_layer_channel(uint32_t k, uint16_t* layer, uint8_t* ch) const {
    if (run_channel_ != kAllChannels) {  // one channel: a plain stack, one step per layer
        *layer = (uint16_t)k;
        *ch = run_channel_;
    } else if (loop_.order == (uint8_t)Order::ChannelsInner) {
        *layer = (uint16_t)(k / loop_.n_channels);
        *ch = (uint8_t)(k % loop_.n_channels);
    } else {
        *ch = (uint8_t)(k / loop_.n_layers);
        *layer = (uint16_t)(k % loop_.n_layers);
    }
}

int32_t SeqEngine::stack_target_for(uint16_t layer, uint8_t ch) const {
    // In 64 bits: layer * dz can leave int32 although the target does not. The narrowing is safe,
    // stack_range_ok() has proven that every target of the run fits before anything moved.
    return (int32_t)((int64_t)stack_start_ + (int64_t)layer * loop_.dz + channels_[ch].z_offset);
}

bool SeqEngine::stack_range_ok(int32_t start, uint8_t* bad_channel) const {
    *bad_channel = 0xFF;
    // A flat program (None) moves nothing: there is no range the start could leave, and
    // SEQ_RUN's stack_start is ignored (validate() already pinned n_layers 1 and dz 0).
    if (loop_.stack_axis_type == (uint8_t)StackAxisType::None) return true;
    int64_t lo = 0, hi = 65535;  // a piezo target is a u16 DAC code
    if (loop_.stack_axis_type == (uint8_t)StackAxisType::Stepper) {
        // A stepper refuses a move outside its travel limits, which would stop the run part-way.
        int32_t axis_lo = INT32_MIN, axis_hi = INT32_MAX;
        hal_.axis_limits(loop_.stack_axis_id, &axis_lo, &axis_hi);
        lo = axis_lo;
        hi = axis_hi;
    }
    if (start < lo || start > hi) return false;
    // Targets are linear in the layer index, so checking both ends covers every layer.
    const int64_t span = (int64_t)(loop_.n_layers - 1) * loop_.dz;
    const bool one = run_channel_ != kAllChannels;  // only the selected channel's planes are visited
    for (uint8_t c = one ? run_channel_ : 0; c < (one ? run_channel_ + 1 : loop_.n_channels); c++) {
        const int64_t first = (int64_t)start + channels_[c].z_offset;
        const int64_t last = first + span;
        if (first < lo || first > hi || last < lo || last > hi) {
            *bad_channel = c;
            return false;
        }
    }
    return true;
}

bool SeqEngine::start(uint32_t now_us, uint32_t wait_timeout_us, int32_t stack_axis_start,
                      uint8_t channel) {
    if (!loaded_ || running()) return false;  // Idle, Done and Failed may all (re)start
    wait_timeout_us_ = wait_timeout_us;
    stack_start_ = stack_axis_start;
    run_channel_ = channel;
    progress_ = SeqProgress{};
    progress_.total_layers = loop_.n_layers;
    progress_.total_channels = run_channels();
    // The camera deadlines (readout done, minimum trigger period) are NOT cleared here: they belong
    // to the cameras, not to the run, and the previous run may have ended microseconds ago.
    for (uint8_t i = 0; i < kMaxCameras; i++) {
        seen_busy_[i] = false;
        stuck_watch_[i] = false;
    }
    stuck_ready_cam_ = -1;
    overlap_hold_valid_ = false;
    step_ = 0;
    cancel_requested_ = false;
    led_on_ = false;
    // Enter the running state BEFORE the first PREP: a restart from Failed must not read
    // the previous run's Failed as "this run failed", so fail() below is the only way there.
    state_ = SeqState::WaitHw;
    // Refuse the whole run before the first move: nothing may be commanded for a stack
    // that would leave the axis range part-way through.
    uint8_t bad_channel = 0;
    if (wait_timeout_us > kMaxDurationUs) {
        fail(SeqError::BadDuration, 0, now_us);
        return true;
    }
    if (channel != kAllChannels && channel >= loop_.n_channels) {
        fail(SeqError::BadChannel, channel, now_us);
        return true;
    }
    if (!stack_range_ok(stack_axis_start, &bad_channel)) {
        fail(SeqError::StackOutOfRange, bad_channel, now_us);
        return true;
    }
    begin_prep(0, now_us);
    if (state_ == SeqState::Failed) return true;  // started, then immediately failed
    wait_deadline_us_ = now_us + wait_timeout_us_;
    return true;
}

void SeqEngine::cancel() { cancel_requested_ = true; }

void SeqEngine::abort(SeqError e, uint32_t now_us) {
    if (running()) fail(e, 0, now_us);
}

bool SeqEngine::command_stack(int32_t target, uint32_t now_us) {
    if (loop_.stack_axis_type == (uint8_t)StackAxisType::None) {
        // Nothing to move and no HAL call. z_settle_us is still honoured, armed at every PREP exactly
        // as for a piezo program, so the field keeps one meaning for every axis type. The host sends 0
        // for a flat program (the program moved nothing; the host settles its own moves), and the
        // first exposure is then scheduled on the first tick.
        (void)target;
        settle_armed_ = true;
        settle_done_us_ = now_us + loop_.z_settle_us;
        return true;
    }
    if (loop_.stack_axis_type == (uint8_t)StackAxisType::Piezo) {
        hal_.set_dac(loop_.stack_axis_id, (uint16_t)target);  // range proven by stack_range_ok()
        settle_armed_ = true;
        settle_done_us_ = now_us + loop_.z_settle_us;
        return true;
    }
    if (!hal_.start_axis_move(loop_.stack_axis_id, target)) return false;
    settle_armed_ = false;  // armed on the first in-position observation
    return true;
}

bool SeqEngine::stack_settled(uint32_t now_us) {
    if (loop_.stack_axis_type == (uint8_t)StackAxisType::Stepper) {
        if (!hal_.axis_in_position(loop_.stack_axis_id)) return false;
        if (!settle_armed_) {
            settle_armed_ = true;
            settle_done_us_ = now_us + loop_.z_settle_us;
        }
    }
    return reached(now_us, settle_done_us_);
}

// End of the run (all steps done, or cancel): command the return move if asked and hand
// over to Returning. Done is only reported once the stack axis is back, because the host
// starts the next XY move on Done.
void SeqEngine::finish(uint32_t now_us) {
    if (led_on_) {
        hal_.set_led_pattern(kNone);
        led_on_ = false;
    }
    if (cancel_requested_ && step_ < total_steps())
        progress_.abort_error = (uint8_t)SeqError::Canceled;
    if (!loop_.return_to_start) {
        end_run(SeqState::Done);
        return;
    }
    if (!command_stack(stack_start_, now_us)) {
        fail(SeqError::MoveFailed, loop_.stack_axis_id, now_us);
        return;
    }
    wait_deadline_us_ = now_us + wait_timeout_us_;
    state_ = SeqState::Returning;
}

void SeqEngine::begin_prep(uint32_t k, uint32_t now_us) {
    uint16_t layer;
    uint8_t chi;
    step_to_layer_channel(k, &layer, &chi);
    const SeqChannel& ch = channels_[chi];
    // Stack axis
    if (!command_stack(stack_target_for(layer, chi), now_us)) {
        fail(SeqError::MoveFailed, loop_.stack_axis_id, now_us);
        return;
    }
    // Filter wheel
    if (ch.filter_wheel != kNone) {
        if (!hal_.start_axis_move(ch.filter_wheel, ch.filter_target)) {
            fail(SeqError::MoveFailed, ch.filter_wheel, now_us);
            return;
        }
    }
    // Intensity pre-arm + LED pattern (loop-context SPI: only ever in PREP)
    if (ch.intensity_dac != kNone) hal_.set_dac(ch.intensity_dac, ch.intensity);
    // The matrix is not strobed by the exposure edges (FastLED is too slow for an ISR), so a
    // lit pattern would bleed into a following TTL-only channel unless PREP turns it off.
    if (ch.led_pattern != kNone) {
        hal_.set_led_pattern(ch.led_pattern);
        led_on_ = true;
    } else if (led_on_) {
        hal_.set_led_pattern(kNone);
        led_on_ = false;
    }
}

bool SeqEngine::hw_ready_for(uint32_t k, uint32_t now_us) {
    uint16_t layer;
    uint8_t chi;
    step_to_layer_channel(k, &layer, &chi);
    const SeqChannel& ch = channels_[chi];
    if (!stack_settled(now_us)) return false;
    // Filter wheel in position?
    if (ch.filter_wheel != kNone && !hal_.axis_in_position(ch.filter_wheel)) return false;
    // Every camera in the mask ready?
    for (uint8_t cam = 0; cam < n_cameras_; cam++) {
        if (!((ch.camera_mask >> cam) & 1)) continue;
        const SeqCameraConfig& cc = cams_[cam];
        if (cc.ready_line != kNone) {
            if (hal_.ready_line(cc.ready_line) != (bool)cc.ready_active_high) return false;
            if (stuck_watch_[cam] && !seen_busy_[cam]) {
                // Reads ready, but was never busy since its last trigger. Give a slow line
                // kReadyStuckMinUs to react before calling it stuck.
                if ((uint32_t)(now_us - last_trigger_us_[cam]) < kReadyStuckMinUs) return false;
                stuck_ready_cam_ = (int8_t)cam;
                return false;
            }
        } else if (readout_valid_[cam] && !reached(now_us, readout_done_us_[cam])) {
            return false;
        }
        if (cc.min_trigger_period_us && trigger_valid_[cam] &&
            (uint32_t)(now_us - last_trigger_us_[cam]) < cc.min_trigger_period_us)
            return false;
    }
    return true;
}

void SeqEngine::schedule_exposures(uint32_t k, uint32_t now_us) {
    uint16_t layer;
    uint8_t chi;
    step_to_layer_channel(k, &layer, &chi);
    const SeqChannel& ch = channels_[chi];
    // The illumination leads the exposure by illum_lead_us (the source's rise time): the light
    // goes on at now + strobe_delay as before, and everything the trigger defines - the edge, the
    // exposure, illumination off, the readout - is pushed later by the lead.
    const uint32_t lead = ch.illum_lead_us;
    // Every max() is taken in OFFSET space (relative to now_us) and only then added to
    // now_us: absolute timestamps cannot be ordered with > across the micros() wrap.
    uint32_t max_end_off = 0, max_hold_off = 0;
    bool hold = false;
    for (uint8_t cam = 0; cam < n_cameras_; cam++) {
        if (!((ch.camera_mask >> cam) & 1)) continue;
        const SeqCameraConfig& cc = cams_[cam];
        const uint32_t illum_off = lead + cc.strobe_delay_us + ch.exposure_us;
        const uint32_t deassert_off =
            (cc.trigger_mode == (uint8_t)TriggerMode::Level) ? illum_off : lead + kEdgePulseUs;
        const uint32_t end_off = (illum_off > deassert_off) ? illum_off : deassert_off;
        ExposurePlan p{};
        p.camera_id = cam;
        p.trigger_mode = cc.trigger_mode;
        p.illum_ttl_mask = ch.illum_ttl_mask;
        p.t_assert_us = now_us + lead;
        p.t_illum_on_us = now_us + cc.strobe_delay_us;
        p.t_illum_off_us = now_us + illum_off;
        p.t_deassert_us = now_us + deassert_off;
        hal_.schedule_exposure(p);
        last_trigger_us_[cam] = now_us + lead;
        trigger_valid_[cam] = true;
        seen_busy_[cam] = false;
        stuck_watch_[cam] = true;
        readout_done_us_[cam] = now_us + end_off + cc.readout_time_us;
        readout_valid_[cam] = true;
        if (end_off > max_end_off) max_end_off = end_off;
        if (!cc.readout_overlap_safe) {
            hold = true;
            if (end_off + cc.readout_time_us > max_hold_off)
                max_hold_off = end_off + cc.readout_time_us;
        }
    }
    cur_exposure_end_us_ = now_us + max_end_off;
    overlap_hold_valid_ = hold;
    overlap_hold_until_us_ = now_us + max_hold_off;
    progress_.frames_fired++;
    progress_.layer = layer;
    progress_.channel = chi;
    state_ = SeqState::Exposing;
}

void SeqEngine::fail(SeqError e, uint8_t detail, uint32_t now_us) {
    hal_.all_off();
    hal_.stop_motion();
    // all_off() cancelled the queued edges: a trigger that had not fired yet never reached its camera,
    // so that camera owes no readout and no minimum period. One that had fired keeps both (the camera
    // is busy whatever the run did), and tick() retires them when they pass.
    for (uint8_t cam = 0; cam < kMaxCameras; cam++) {
        if (trigger_valid_[cam] && !reached(now_us, last_trigger_us_[cam])) {
            trigger_valid_[cam] = false;
            readout_valid_[cam] = false;
        }
    }
    progress_.abort_error = (uint8_t)e;
    progress_.abort_detail = detail;
    end_run(SeqState::Failed);
}

void SeqEngine::end_run(SeqState terminal) {
    state_ = terminal;
    hal_.run_ended();
}

void SeqEngine::watch_ready_lines() {
    for (uint8_t cam = 0; cam < n_cameras_; cam++) {
        const SeqCameraConfig& cc = cams_[cam];
        if (cc.ready_line == kNone || !stuck_watch_[cam] || seen_busy_[cam]) continue;
        if (hal_.ready_line(cc.ready_line) != (bool)cc.ready_active_high) seen_busy_[cam] = true;
    }
}

// Validation bounds every duration, not the gap between two uses of one camera (three 800 s
// exposures on another camera fit), and a run's Done does not end its cameras' readout. So each
// deadline is dropped the moment it passes, whether or not a run is on: a timestamp left standing
// for 2^31 us would read as still ahead and hold its channel until WaitTimeout.
void SeqEngine::retire_camera_timing(uint32_t now_us) {
    for (uint8_t cam = 0; cam < kMaxCameras; cam++) {
        if (readout_valid_[cam] && reached(now_us, readout_done_us_[cam])) readout_valid_[cam] = false;
        if (trigger_valid_[cam] &&
            reached(now_us, last_trigger_us_[cam] + cams_[cam].min_trigger_period_us))
            trigger_valid_[cam] = false;
    }
}

void SeqEngine::tick(uint32_t now_us) {
    retire_camera_timing(now_us);
    if (running()) watch_ready_lines();
    switch (state_) {
        case SeqState::WaitHw:
            // A cancel while waiting winds down at once: no further frame, and no waiting
            // out a camera-ready line that may never assert. One thing is waited for: a stepper
            // stack axis still moving to this step's plane. The run ends (and a return move is
            // commanded) only once it is in position, so that no sequencer move is in flight
            // when run_ended() hands the axis back.
            if (cancel_requested_) {
                if (loop_.stack_axis_type != (uint8_t)StackAxisType::Stepper ||
                    hal_.axis_in_position(loop_.stack_axis_id)) {
                    finish(now_us);
                    break;
                }
                if (reached(now_us, wait_deadline_us_))
                    fail(SeqError::WaitTimeout, loop_.stack_axis_id, now_us);
                break;
            }
            if (hw_ready_for(step_, now_us)) {
                schedule_exposures(step_, now_us);
                break;
            }
            if (stuck_ready_cam_ >= 0) {
                fail(SeqError::ReadyLineStuck, (uint8_t)stuck_ready_cam_, now_us);
                break;
            }
            if (reached(now_us, wait_deadline_us_)) fail(SeqError::WaitTimeout, 0, now_us);
            break;
        case SeqState::Exposing: {
            if (!reached(now_us, cur_exposure_end_us_)) break;
            if (overlap_hold_valid_ && !reached(now_us, overlap_hold_until_us_)) break;
            // Exposure over -> readout window begins: advance and PREP the next step
            // NOW — this is the overlap that hides filter/z moves behind readout.
            step_++;
            if (cancel_requested_ || step_ >= total_steps()) {
                finish(now_us);
                break;
            }
            begin_prep(step_, now_us);
            if (state_ == SeqState::Failed) break;  // begin_prep may fail()
            wait_deadline_us_ = now_us + wait_timeout_us_;
            state_ = SeqState::WaitHw;
            break;
        }
        case SeqState::Returning:
            if (stack_settled(now_us)) {
                end_run(SeqState::Done);
                break;
            }
            if (reached(now_us, wait_deadline_us_))
                fail(SeqError::WaitTimeout, loop_.stack_axis_id, now_us);
            break;
        default:
            break;
    }
}

}  // namespace seq
