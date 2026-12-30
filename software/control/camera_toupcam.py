import math
import time
from typing import Optional, Tuple, Sequence, Dict

import numpy as np
import pydantic

import control.utils
import squid.logging
from squid.abc import (
    AbstractCamera,
    CameraAcquisitionMode,
    CameraError,
    CameraGainRange,
    CameraFrameFormat,
    CameraPixelFormat,
    CameraFrame,
)
from squid.config import CameraConfig, ToupcamCameraModel
import control._def
from control._def import *

import threading
import control.toupcam as toupcam
from control.toupcam_exceptions import hresult_checker

log = squid.logging.get_logger(__name__)

# IoControl line numbers (toupcam.h): 0 opto-isolated input, 1 opto-isolated output, 2 GPIO0, 3 GPIO1.
_GPIO1_IO_LINE = 3
# TOUPCAM_IOCONTROLTYPE_GET/SET_GPIODIR value for an output. toupcam.h and the SDK's HTML manual both say
# "0x00 => Input, 0x01 => Output" (checked in the 2024-10, 2025-06 and 2026-10 SDKs); the Python binding's
# comment, "0x01 => Input, 0x02 => Output", repeats GET_SUPPORTEDMODE's encoding by mistake.  The LEVEL trigger
# path's write of 0 to make GPIO0 an input agrees with the header.
_GPIODIR_OUTPUT = 0x01
# TOUPCAM_IOCONTROLTYPE_GET_SUPPORTEDMODE bit for a line that can be an output (0x01 is input).
_IO_SUPPORTS_OUTPUT = 0x02
# Models that drive GPIO1 as it is set but do not report it: every read-back of the line answers the same
# whatever was written, so the trigger-ready output is set on them and not asked about (asked, the direction
# check could only refuse a line that works).  ITR10CMOS26000KMA, bench 2026-11-23, SDK 60.32891.20261012:
# GET_GPIODIR 0, GET_OUTPUTMODE 0, GET_OUTPUTINVERTER 1 and GET_USERVALUE 0 before and after each write, while
# the controller's ready input followed the direction, the inverter and the user value; gated on the line,
# every frame of the bursts arrived, each trigger about 40 ms after the previous exposure ended.  Add a model
# only after checking the line from the controller's side: nothing on the camera's side can tell this from a
# camera that left GPIO1 an input.
_GPIO1_SETTINGS_NOT_READ_BACK = {ToupcamCameraModel.ITR10CMOS26000KMA}

# Mono format above 8 bits a sensor really delivers, (unbinned, binned).  Requesting any of them selects one
# SDK mode and the sensor decides the depth per resolution; the SDK cannot be asked (it reports RAW16
# throughout).  Verified on the ITR3CMOS26000KMA (2026-09-15): unbinned frames are true 16-bit, while 2x2 and
# 3x3 frames have their low four bits zero in every pixel (12-bit, left-aligned, so a clipped pixel reads
# 65520).  The ITR10CMOS26000KMA has no plain 12-bit mode (RAW8, RAW16 and RAW12PACK only): unbinned it uses
# the packed 12-bit mode, which saves USB bandwidth, and binned, where the packed mode is not available, the
# 16-bit mode carrying 12-bit data on the same scale as the packed frames (per the bench driver that ran on
# it, 2026-10; not yet checked with the low-bits test).  Add a model after checking the low bits of one of its
# binned frames; unlisted models keep the requested label.
_DELIVERED_PIXEL_FORMAT = {
    ToupcamCameraModel.ITR3CMOS26000KMA: (CameraPixelFormat.MONO16, CameraPixelFormat.MONO12),
    ToupcamCameraModel.ITR10CMOS26000KMA: (CameraPixelFormat.MONO12PACKED, CameraPixelFormat.MONO12),
}


class ToupCamCapabilities(pydantic.BaseModel):
    binning_to_resolution: Dict[Tuple[int, int], Tuple[int, int]]
    max_bit_depth: int  # the ADC depth; the SDK scales black level by it in 16-bit mode
    has_fan: bool
    has_TEC: bool
    has_low_noise_mode: bool
    has_black_level: bool


class StrobeInfo(pydantic.BaseModel):
    strobe_time_us: float
    trigger_delay_us: float


def get_sn_by_model(camera_model: ToupcamCameraModel):
    try:
        device_list = toupcam.Toupcam.EnumV2()
    except:
        log.error("Problem generating Toupcam device list")
        return None
    for dev in device_list:
        if dev.displayname == camera_model.value:
            return dev.id
    return None  # return None if no device with the specified model_name is connected


class ToupcamCamera(AbstractCamera):
    TOUPCAM_OPTION_RAW_RAW_VAL = 1
    TOUPCAM_OPTION_RAW_RGB_VAL = 0
    PIXEL_SIZE_UM = 3.76

    # (width, height, pixel_bits) combos we've already warned have no rolling shutter strobe timing.
    _warned_unknown_strobe = set()

    @staticmethod
    def _event_callback(event_number, camera):
        if event_number == toupcam.TOUPCAM_EVENT_IMAGE:
            camera._on_frame_callback()

    @staticmethod
    def _tdib_width_bytes(w):
        return (w * 24 + 31) // 32 * 4

    @staticmethod
    def _reset_precise_framerate(camera: toupcam.Toupcam) -> Optional[float]:
        """
        Set the precise framerate to its maximum and return that maximum in fps, or None if the camera
        rejected the read.
        """
        log = squid.logging.get_logger("ToupcamCamera._reset_precise_framerate")
        # MAX_PRECISE_FRAMERATE can be rejected by the camera in certain
        # transient states (notably right after a TRIGGER option flip), and
        # is not relevant for trigger modes anyway — PRECISE_FRAMERATE only
        # paces continuous/video mode.
        try:
            max_framerate_tenths_fps = camera.get_Option(toupcam.TOUPCAM_OPTION_MAX_PRECISE_FRAMERATE)
        except toupcam.HRESULTException as ex:
            log.warning(f"get max_framerate fail (using fallback) --> {control.toupcam_exceptions.explain(ex)}")
            return None

        # need reset value, because the default value is only 90% of setting value
        try:
            camera.put_Option(toupcam.TOUPCAM_OPTION_PRECISE_FRAMERATE, max_framerate_tenths_fps)
        except toupcam.HRESULTException as ex:
            log.warning(f"put max_framerate fail (skipping) --> {control.toupcam_exceptions.explain(ex)}")
        return max_framerate_tenths_fps / 10.0

    @staticmethod
    def _calculate_strobe_info(
        camera: toupcam.Toupcam,
        pixel_size: int,
        exposure_time_ms: float,
        capabilities: ToupCamCapabilities,
        global_reset: bool = False,
    ) -> StrobeInfo:
        log = squid.logging.get_logger("ToupcamCamera._calculate_strobe_delay")

        if global_reset:
            # Every row starts exposing at once, so there is no rolling-shutter delay to wait out.  The precise
            # framerate only paces continuous mode, where global reset is off, so it needs no reset here either.
            return StrobeInfo(strobe_time_us=0, trigger_delay_us=0)

        # use camera arguments such as resolutuon, ROI, exposure time, set max FPS, bandwidth to calculate the trigger delay time

        max_framerate_fps = ToupcamCamera._reset_precise_framerate(camera)
        if max_framerate_fps is None:
            # Fall back to a high value so vheight floors at roi_height + 56 (the sensor minimum) when the read
            # fails, instead of propagating out and breaking the mode switch.
            max_framerate_fps = 600.0

        pixel_bits = pixel_size * 8
        line_length = 0
        low_noise = 0

        try:
            resolution_width, resolution_height = camera.get_Size()
        except toupcam.HRESULTException as ex:
            log.exception("get resolution fail, hr=0x{:x}".format(ex.hr))
            raise

        xoffset, yoffset, roi_width, roi_height = camera.get_Roi()

        try:
            bandwidth = camera.get_Option(toupcam.TOUPCAM_OPTION_BANDWIDTH)
        except toupcam.HRESULTException as ex:
            log.exception("get badwidth fail, hr=0x{:x}".format(ex.hr))
            raise

        if capabilities.has_low_noise_mode:
            try:
                low_noise = camera.get_Option(toupcam.TOUPCAM_OPTION_LOW_NOISE)
            except toupcam.HRESULTException as ex:
                log.exception("get low_noise fail, hr=0x{:x}".format(ex.hr))

        if resolution_width == 6224 and resolution_height == 4168:
            if pixel_bits == 8:
                line_length = 1200 * (roi_width / 6224)
                if line_length < 450:
                    line_length = 450
            elif pixel_bits == 16:
                if low_noise == 1:
                    line_length = 5000
                elif low_noise == 0:
                    line_length = 2500
        elif resolution_width == 3104 and resolution_height == 2084:
            if pixel_bits == 8:
                line_length = 906
            elif pixel_bits == 16:
                line_length = 1200
        elif resolution_width == 2064 and resolution_height == 1386:
            if pixel_bits == 8:
                line_length = 454
            elif pixel_bits == 16:
                line_length = 790

        if not line_length:
            # No row timing for this sensor / resolution (eg: the ITR10CMOS26000KMA's 6208x4168), so we can't
            # calculate a rolling shutter strobe.  Report none rather than dividing by zero; hardware trigger mode
            # needs global reset (ENABLE_TOUPCAM_GLOBAL_RESET) on such a camera.
            if (resolution_width, resolution_height, pixel_bits) not in ToupcamCamera._warned_unknown_strobe:
                ToupcamCamera._warned_unknown_strobe.add((resolution_width, resolution_height, pixel_bits))
                log.warning(
                    f"No rolling shutter timing for {resolution_width}x{resolution_height} at {pixel_bits} bits, "
                    "using a strobe time of 0."
                )
            return StrobeInfo(strobe_time_us=0, trigger_delay_us=0)

        line_length = int(line_length / (bandwidth / 100.0))
        row_time = line_length / 72

        vheight = 72000000 / (max_framerate_fps * line_length)
        if vheight < roi_height + 56:
            vheight = roi_height + 56

        """
        The trigger delay in [ms].  This is the time after the trigger but before the camera actually
        starts the exposure.  For larger exposure times, this is ~0.  But for small exposure times this
        can actually be multiples of the exposure time.  It's included in the strobe time since it looks
        like strobe delay for both hardware and software trigger purposes.  See the "TRG_DELAY&ROW_TIME&TOTAL_RESET"
        pdf from toupcam.
        """
        exposure_time_us = exposure_time_ms * 1000.0
        exposure_length = int(72 * exposure_time_us / line_length)

        if vheight >= exposure_length - 1:
            shr = vheight - exposure_length
        else:
            shr = 1

        trigger_delay_us = (shr * line_length) / 72
        strobe_time = int(vheight * row_time)

        log.debug(
            f"New strobe time calculated as {strobe_time} [us]. {resolution_width=}, {resolution_height=}, {pixel_bits=}, {line_length=}, {low_noise=}, {vheight=}, {trigger_delay_us=}"
        )

        return StrobeInfo(strobe_time_us=strobe_time, trigger_delay_us=trigger_delay_us)

    @staticmethod
    def _open(index=None, sn=None) -> Tuple[toupcam.Toupcam, ToupCamCapabilities]:
        log = squid.logging.get_logger("ToupcamCamera._open")
        log.info(f"Opening toupcam with {index=}, {sn=}")
        devices = toupcam.Toupcam.EnumV2()
        if len(devices) <= 0:
            raise ValueError("There are no Toupcam V2 devices.  Is the camera connected and powered on?")

        if index is not None and sn is not None:
            raise ValueError("You specified both a device index and a sn, this is not allowed.")

        if sn is not None:
            sn_matches = [idx for idx in range(len(devices)) if devices[idx].id == sn]
            if not len(sn_matches):
                all_sn = [d.id for d in devices]
                raise ValueError(f"Could not find camera with SN={sn}, options are: {','.join(all_sn)}")

        for idx, device in enumerate(devices):
            log.info(
                "Camera {}: {}: flag = {:#x}, preview = {}, still = {}".format(
                    idx,
                    device.displayname,
                    device.model.flag,
                    device.model.preview,
                    device.model.still,
                )
            )

        for r in devices[index].model.res:
            log.info("\t = [{} x {}]".format(r.width, r.height))

        resolution_list = []
        for r in devices[index].model.res:
            resolution_list.append((r.width, r.height))
        if len(resolution_list) == 0:
            raise ValueError("No resolutions found for camera")
        resolution_list.sort(key=lambda x: x[0] * x[1], reverse=True)

        highest_res = resolution_list[0]

        binning_res = {}
        for res in resolution_list:
            x_binning = int(highest_res[0] / res[0])
            y_binning = int(highest_res[1] / res[1])
            binning_res[(x_binning, y_binning)] = res

        camera = toupcam.Toupcam.Open(devices[index].id)
        capabilities = ToupCamCapabilities(
            binning_to_resolution=binning_res,
            max_bit_depth=camera.MaxBitDepth(),
            has_fan=(devices[index].model.flag & toupcam.TOUPCAM_FLAG_FAN) > 0,
            has_TEC=(devices[index].model.flag & toupcam.TOUPCAM_FLAG_TEC_ONOFF) > 0,
            has_low_noise_mode=(devices[index].model.flag & toupcam.TOUPCAM_FLAG_LOW_NOISE) > 0,
            has_black_level=(devices[index].model.flag & toupcam.TOUPCAM_FLAG_BLACKLEVEL) > 0,
        )

        return camera, capabilities

    def __init__(self, config: CameraConfig, hw_trigger_fn, hw_set_strobe_delay_ms_fn):
        super().__init__(config, hw_trigger_fn, hw_set_strobe_delay_ms_fn)

        self._current_frame: Optional[CameraFrame] = None
        self._camera: Optional[toupcam.Toupcam] = None

        # These are used only in both software and hw trigger mode.  We use them to make sure we don't send a trigger
        # when a frame is already in progress.  The send_trigger method should be the only one setting this to True
        # (and setting the timestamp), and the raw frame callback can set the _trigger_sent to False when
        # it receives a frame.
        self._trigger_sent = False
        self._last_trigger_timestamp = 0

        # _raw_camera_stream_started keeps track of the ToupcamCamera <-> hardware stream. This should always be running,
        # because it is how we get notified by the camera that new frames are available.  Our _on_frame_callback
        # is what the camera driver calls when a new frame is available.
        self._raw_camera_stream_started = False
        self._raw_frame_callback_lock = threading.Lock()
        (self._camera, self._capabilities) = ToupcamCamera._open(index=0)
        self._pixel_format = self._config.default_pixel_format
        self._binning = self._config.default_binning
        # The black level as set, on the 8-bit scale.  The SDK takes it on the current mode's scale, so a mode switch
        # re-sends it (see _change_pixel_format); like the exposure time it is stored here rather than read back.
        self._black_level = self._config.default_black_level
        # See _set_global_reset.  None until _configure_camera writes the option, so that first write is never
        # skipped as a no-op; _global_reset_supported goes False when the camera rejects that first write, or a later
        # one with E_NOTIMPL.
        self._global_reset_enabled: Optional[bool] = None
        self._global_reset_supported = True
        # True only while the camera has confirmed LEVEL trigger + global reset (the HARDWARE_TRIGGER_GLOBAL_RESET
        # opt-in): set by _apply_global_reset_mode after the read-back, cleared on every acquisition mode change.
        self._global_reset_verified = False

        # Since we need to set the on-camera exposure time different depending on our trigger mode
        # (eg: sometimes we compensate for a strobe delay when hardware triggering), we can't back
        # out our users' exposure time easily from the camera value.  To get around this, we need
        # to store the exposure time they give to us.
        #
        # Because it is better than nothing, we initialize our stored value to whatever is on the
        # camera at startup (but then set_exposure_time will modify it when a user sets exposure time)
        self._exposure_time = self._get_raw_exposure_time()

        # toupcam temperature
        self.temperature_reading_callback = None
        self.terminate_read_temperature_thread = False
        self.thread_read_temperature = threading.Thread(target=self._check_temperature, daemon=True)
        self.thread_read_temperature.start()

        self._configure_camera()
        try:
            self._check_opt_in_support()
        except CameraError:
            # Refused at open: nothing of this object may outlive the refusal. The temperature thread holds it,
            # and an open SDK handle would keep the camera busy for the next open in this process.
            self.terminate_read_temperature_thread = True
            self.thread_read_temperature.join(timeout=3.0)  # its loop sleeps 2 s between reads
            self._camera.Close()
            raise
        self._start_raw_camera_stream()
        self._update_internal_settings()

        # Per-frame timing diagnostics — accumulates a small rolling window
        # in _on_frame_callback and logs every N frames so we can see where
        # the per-frame time goes in continuous vs trigger mode.
        self._diag_last_callback_start_ns: Optional[int] = None
        self._diag_frame_log_every = 30
        self._log_startup_option_dump()

    def _log_startup_option_dump(self):
        """Dump every Toupcam option that plausibly affects FPS so we can
        compare configured state against what the diagnostic log claims.
        Runs once at construction; suppresses errors so unsupported options
        on a given SKU don't abort startup."""
        rate_options = [
            ("TRIGGER", toupcam.TOUPCAM_OPTION_TRIGGER),
            ("PRECISE_FRAMERATE", toupcam.TOUPCAM_OPTION_PRECISE_FRAMERATE),
            ("MAX_PRECISE_FRAMERATE", toupcam.TOUPCAM_OPTION_MAX_PRECISE_FRAMERATE),
            ("FRAMERATE_LIMIT", toupcam.TOUPCAM_OPTION_FRAMERATE),
            ("BANDWIDTH", toupcam.TOUPCAM_OPTION_BANDWIDTH),
            ("DDR_DEPTH", toupcam.TOUPCAM_OPTION_DDR_DEPTH),
            ("RAW", toupcam.TOUPCAM_OPTION_RAW),
            ("LINEAR", toupcam.TOUPCAM_OPTION_LINEAR),
            ("CURVE", toupcam.TOUPCAM_OPTION_CURVE),
            ("MULTITHREAD", toupcam.TOUPCAM_OPTION_MULTITHREAD),
            ("LOW_NOISE", toupcam.TOUPCAM_OPTION_LOW_NOISE),
            ("PIXEL_FORMAT", toupcam.TOUPCAM_OPTION_PIXEL_FORMAT),
            ("GLOBAL_RESET_MODE", toupcam.TOUPCAM_OPTION_GLOBAL_RESET_MODE),
        ]
        parts = []
        for name, opt in rate_options:
            try:
                parts.append(f"{name}={self._camera.get_Option(opt)}")
            except Exception:
                parts.append(f"{name}=?")
        try:
            ae = self._camera.get_AutoExpoEnable()
            parts.append(f"AUTOEXP={ae}")
        except Exception:
            parts.append("AUTOEXP=?")
        self._log.info("Toupcam startup option dump: " + ", ".join(parts))

    def _start_raw_camera_stream(self):
        """
        Make sure the camera is setup to tell us when frames are available.
        """
        try:
            self._log.debug("Starting raw stream in PullModeWithCallback.")
            self._camera.StartPullModeWithCallback(self._event_callback, self)
            self._raw_camera_stream_started = True
        except toupcam.HRESULTException as ex:
            self._raw_camera_stream_started = False
            self._log.exception("failed to start camera, hr=0x{:x}".format(ex.hr))
            raise ex

    def _on_frame_callback(self):
        """
        This is the callback that we have the toupcam software call when a frame is ready.  It should always be running.
        """
        callback_start_ns = time.perf_counter_ns()
        with self._raw_frame_callback_lock:
            # Since we are receiving a frame callback, we know things are setup properly.
            self._raw_camera_stream_started = True

            # Make sure that if this was triggered by a software trigger, or we switched to software triggering
            # while waiting for this frame, that we allow subsequent software triggers.
            self._trigger_sent = False

            # get the image from the camera
            #
            # Read the buffer and pixel size into locals once: _update_internal_settings()
            # can swap the buffer (it now does so under this lock, but only when the size
            # changes), and _get_pixel_size_in_bytes() is an SDK round trip. One read each
            # keeps the PullImageV2 fill and the np.frombuffer view on the same object.
            read_buffer = self._internal_read_buffer
            pixel_size_bytes = self._get_pixel_size_in_bytes()
            pull_start_ns = time.perf_counter_ns()
            try:
                self._camera.PullImageV2(
                    read_buffer, pixel_size_bytes * 8, None
                )  # the second camera is number of bits per pixel - ignored in RAW mode
            except toupcam.HRESULTException as ex:
                # TODO(imo): Propagate error in some way and handle
                self._log.error("pull image failed, hr=0x{:x}".format(ex.hr))
            pull_done_ns = time.perf_counter_ns()

            this_frame_id = (self._current_frame.frame_id if self._current_frame else 0) + 1
            this_timestamp = time.time()
            this_frame_format = self.get_frame_format()
            this_pixel_format = self.get_pixel_format()

            if this_frame_format != CameraFrameFormat.RAW:
                self._log.error("Only RAW CameraFrameFormat are supported, cannot handle frame.")
                return

            (x_offset, y_offset, width, height) = self.get_region_of_interest()
            if pixel_size_bytes == 1:
                raw_image = np.frombuffer(read_buffer, dtype="uint8")
            elif pixel_size_bytes == 2:
                raw_image = np.frombuffer(read_buffer, dtype="uint16")
            current_raw_image = raw_image.reshape(height, width)

            process_start_ns = time.perf_counter_ns()
            frame = self._process_raw_frame(current_raw_image)
            if this_pixel_format == CameraPixelFormat.MONO12PACKED:
                # PullImageV2 unpacks the pixels to [0, 4095], but the 16-bit container formats are left-aligned
                # (a clipped MONO12 pixel reads 65520, see CameraPixelFormat.max_value).  Shift up to match, so
                # intensities don't jump when binning switches between MONO12PACKED and MONO12.  Done after
                # processing, in place on its copy (the raw view over the read buffer is read-only), so the frame
                # isn't allocated a second time.
                frame = np.left_shift(frame, 4, out=frame if frame.flags.writeable else None)
            current_frame = CameraFrame(
                frame_id=this_frame_id,
                timestamp=this_timestamp,
                frame=frame,
                frame_format=this_frame_format,
                frame_pixel_format=this_pixel_format,
            )
            process_done_ns = time.perf_counter_ns()

            # Before releasing the lock, set the new current fram with the incremented frame id so other methods can
            # see we have a new frame. This should be the only place we modify _current_frame outside of init, and
            # since we hold a lock this whole time, we know that the frame id is still correct.
            self._current_frame = current_frame

        # Propagate the local copy so we are sure it's the correct frame that goes out.
        propagate_start_ns = time.perf_counter_ns()
        self._propogate_frame(current_frame)
        propagate_done_ns = time.perf_counter_ns()

        # Per-frame timing diagnostic — logged every N frames so we can spot
        # which stage paces continuous mode. Inter-frame interval is the gap
        # between consecutive callback entries; pull/process/propagate are
        # per-stage durations. All in milliseconds.
        if this_frame_id % self._diag_frame_log_every == 0:
            inter_frame_ms = (
                (callback_start_ns - self._diag_last_callback_start_ns) / 1e6
                if self._diag_last_callback_start_ns is not None
                else 0.0
            )
            try:
                mode_name = self.get_acquisition_mode().name
            except Exception:
                mode_name = "?"
            self._log.info(
                f"frame {this_frame_id} ({mode_name}): "
                f"interval={inter_frame_ms:.1f}ms "
                f"pull={(pull_done_ns - pull_start_ns) / 1e6:.1f}ms "
                f"process={(process_done_ns - process_start_ns) / 1e6:.1f}ms "
                f"propagate={(propagate_done_ns - propagate_start_ns) / 1e6:.1f}ms "
                f"total={(propagate_done_ns - callback_start_ns) / 1e6:.1f}ms"
            )
        self._diag_last_callback_start_ns = callback_start_ns

    def _update_internal_settings(self, send_exposure=True):
        """
        This needs to be called when a camera side setting changes that needs a:
          * read buffer size update
          * strobe delay recalc

        It might be called in a performance sensitive context, so you should make sure any updates here
        are as fast as they can be.
        """
        # resize the buffer
        _, _, width, height = self._camera.get_Roi()

        # calculate buffer size
        pixel_size = self._get_pixel_size_in_bytes()
        if self.get_frame_format() == CameraFrameFormat.RGB and pixel_size != 4:
            buffer_size = ToupcamCamera._tdib_width_bytes(width * pixel_size * 8) * height
        else:
            buffer_size = width * pixel_size * height
        # create the buffer
        #
        # Only reallocate when the size actually changes.  set_exposure_time() lands here on
        # every channel switch with the size unchanged, where a fresh bytes() is both a
        # needless multi-MB zero-fill and the reassignment that races _on_frame_callback.
        # When the size does change, swap under the frame callback lock so an in-flight
        # callback can't have its buffer replaced mid-frame.  The strobe work below stays
        # outside the lock: it issues SDK queries and an MCU round trip.  (getattr because
        # the first call into here comes from __init__, before the attribute exists.)
        if len(getattr(self, "_internal_read_buffer", b"")) != buffer_size:
            with self._raw_frame_callback_lock:
                self._internal_read_buffer = bytes(buffer_size)

        image_exposure_time_ms = self.get_exposure_time()
        camera_exposure_time_ms = self._calculate_camera_exposure_time(image_exposure_time_ms)
        self._strobe_info = ToupcamCamera._calculate_strobe_info(
            camera=self._camera,
            pixel_size=self._get_pixel_size_in_bytes(),
            exposure_time_ms=camera_exposure_time_ms,
            capabilities=self._capabilities,
            # Two opt-ins put the sensor in global reset, with different strobe models: ENABLE_TOUPCAM_GLOBAL_RESET
            # fires the illumination at the trigger (no delay at all); HARDWARE_TRIGGER_GLOBAL_RESET keeps the
            # camera's trigger latency (see get_strobe_time).  Each keeps its model until the bench settles it.
            global_reset=bool(self._global_reset_enabled and ENABLE_TOUPCAM_GLOBAL_RESET),
        )
        if self._hw_set_strobe_delay_ms_fn and self.get_acquisition_mode() == CameraAcquisitionMode.HARDWARE_TRIGGER:
            self._hw_set_strobe_delay_ms_fn(self.get_strobe_time())

        if send_exposure:
            self._calculate_and_set_camera_exposure_time(image_exposure_time_ms)

        self._log.debug(
            f"image size: {width=} x {height=}, {buffer_size=}, strobe_time={self.get_strobe_time()} [ms], exposure_time={self.get_exposure_time()} [ms], full frame time={self.get_total_frame_time()} [ms], {send_exposure=}"
        )

    def _check_temperature(self):
        while not self.terminate_read_temperature_thread:
            time.sleep(2)
            temperature = self.get_temperature()
            if self.temperature_reading_callback is not None:
                try:
                    self.temperature_reading_callback(temperature)
                except TypeError as ex:
                    self._log.error("Temperature read callback failed due to error: " + repr(ex))
                    pass

    def _configure_camera(self):
        """
        Run our initial configuration to get the camera into a know and safe starting state.
        """
        # Disable auto-exposure BEFORE StartPullModeWithCallback runs. The Toupcam
        # SDK's OPTION_DDR_DEPTH "auto" default caches only one frame in video
        # mode when auto-exposure is enabled (per the SDK doc), which forces the
        # host PullImage path to serialize with sensor readout — observed as
        # ~2 fps continuous mode when the stream was started fresh in continuous
        # mode versus ~10 fps when started in trigger mode and flipped. Squid
        # sets exposure explicitly per channel, so disabling auto-exposure has
        # no user-visible effect besides unlocking full DDR buffering.
        try:
            self._camera.put_AutoExpoEnable(False)
        except toupcam.HRESULTException as ex:
            self._log.warning(f"Could not disable auto-exposure: {control.toupcam_exceptions.explain(ex)}")

        if self._capabilities.has_low_noise_mode:
            self._camera.put_Option(toupcam.TOUPCAM_OPTION_LOW_NOISE, 0)

        self._set_fan_speed(self._config.default_fan_speed)

        # set temperature
        if self._config.default_temperature is None:
            if self._capabilities.has_TEC:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_TEC, 0)
                self._log.info("TEC disabled (default_temperature is None)")
        else:
            self.set_temperature(self._config.default_temperature)

        self._set_global_reset(self.get_acquisition_mode())

        # We can't trigger update_internal_settings yet, because the strobe calc will fail.  So set the res
        # using the raw helper.  This goes before the pixel format since MONO12PACKED is only valid at 1x1.
        (width, height) = self._capabilities.binning_to_resolution[self._binning]
        self._raw_set_resolution(width, height)

        self._raw_set_frame_format(CameraFrameFormat.RAW)
        self._change_pixel_format(self._delivered_format(self._pixel_format))
        if not self._capabilities.has_black_level:
            self._log.warning("Black level is not supported by this toupcam model, ignoring default black level value")

        # TODO: Do hardware cropping here (set ROI)

    def _set_global_reset(self, acquisition_mode: CameraAcquisitionMode):
        """
        Global reset mode, if the camera supports it and either opt-in asks for it, is on in hardware trigger mode
        and off otherwise.  The opt-ins are ENABLE_TOUPCAM_GLOBAL_RESET, and HARDWARE_TRIGGER_GLOBAL_RESET with a
        LEVEL trigger (the sequenced-acquisition exposure model, which _apply_global_reset_mode then verifies on
        the camera).  This is the only place the option is written, so _global_reset_enabled always says what the
        sensor is in - and leaving hardware trigger mode turns it off whichever opt-in turned it on.

        With global reset every row starts exposing at once, so the illumination needs no strobe delay.  But the rows
        keep integrating until they're read out, so the image is only flat if the light is off before the readout
        starts.  Only hardware trigger mode does that: the microcontroller pulses the illumination for exactly the
        exposure.  In software trigger mode the illumination stays on until the frame has been read (and between
        frames in live), and in continuous mode it is steady, so there global reset would shade the image top to
        bottom and halve the frame rate (measured on an ITR10CMOS26000KMA).  The option is changed with the stream
        stopped, so a change costs a stream restart.
        """
        enabled = acquisition_mode == CameraAcquisitionMode.HARDWARE_TRIGGER and (
            ENABLE_TOUPCAM_GLOBAL_RESET or control._def.use_level_trigger_global_reset()
        )
        if enabled == self._global_reset_enabled or not self._global_reset_supported:
            return
        with self._pause_streaming():
            try:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_GLOBAL_RESET_MODE, 1 if enabled else 0)
            except toupcam.HRESULTException as ex:
                if self._global_reset_enabled is not None:
                    # Once a write has succeeded only "not supported" means the option is unsupported.  Any other
                    # failure left the camera in its previous state, so keep ours matching it and raise.  The first
                    # write is exempt: it is normally the flag-off write of 0 at startup, and not every model is known
                    # to answer an unknown option with E_NOTIMPL, so it must not stop the camera from opening.
                    hresult_checker(ex, "E_NOTIMPL")
                self._log.info(
                    f"Global reset mode not supported by this camera: {control.toupcam_exceptions.explain(ex)}"
                )
                self._global_reset_supported = False
                self._global_reset_enabled = False
                return
        self._global_reset_enabled = enabled
        self._log.info(f"Global reset mode {'enabled' if enabled else 'disabled'}.")

    def _change_pixel_format(self, pixel_format: CameraPixelFormat):
        """Switch the SDK mode and re-send the black level, whose scale depends on the mode.  Call with the stream stopped."""
        self._raw_set_pixel_format(pixel_format)
        if self._capabilities.has_black_level:
            self.set_black_level(self._black_level)

    def set_temperature_reading_callback(self, func):
        self.temperature_reading_callback = func

    def _get_raw_exposure_time(self) -> float:
        return self._camera.get_ExpoTime() / 1000.0  # microseconds -> milliseconds

    def close(self):
        self.terminate_read_temperature_thread = True
        self.thread_read_temperature.join()
        self._set_fan_speed(0)
        self._camera.Close()
        self._camera = None

    def start_streaming(self):
        self._log.info("start streaming requested")
        if not self._raw_camera_stream_started:
            self._start_raw_camera_stream()

    def stop_streaming(self):
        self._camera.Stop()
        self._raw_camera_stream_started = False
        self._trigger_sent = False  # a frame in flight is lost with the stream; don't wait out its timeout

    def get_is_streaming(self):
        return self._raw_camera_stream_started

    def set_exposure_time(self, exposure_time_ms: float):
        # Since we have to set the on-camera exposure time differently depending on the trigger mode
        # and the calculated strobe delay, it is tricky to get the exposure time from the
        # camera.  To get around this, we store it.
        self._exposure_time = exposure_time_ms

        self._update_internal_settings(send_exposure=True)

    def _calculate_camera_exposure_time(self, image_exposure_time_ms):
        exposure_for_camera_ms = image_exposure_time_ms
        # In the calls below, we need to make sure we convert to microseconds.
        if self.get_acquisition_mode() == CameraAcquisitionMode.HARDWARE_TRIGGER:
            # Only add the strobe_time_us, and not strobe_time_us + trigger_delay_us.  We'll tell the lighting
            # to come on at strobe_time_us + trigger_delay_us since that's when the common (all row) exposure time
            # starts, but if we tell that to the camera we'll get an extra trigger_delay_us of exposure.
            exposure_for_camera_ms += self._strobe_info.strobe_time_us / 1000.0

        return exposure_for_camera_ms

    def _calculate_and_set_camera_exposure_time(self, image_exposure_time_ms):
        exposure_for_camera_us = int(self._calculate_camera_exposure_time(image_exposure_time_ms) * 1000.0)
        self._log.debug(
            f"Sending exposure {exposure_for_camera_us} [us] to camera for image_exposure_time={1000 * image_exposure_time_ms} [us]"
        )
        self._camera.put_ExpoTime(exposure_for_camera_us)

    def get_exposure_time(self) -> float:
        return self._exposure_time

    def get_exposure_limits(self) -> Tuple[float, float]:
        (min_exposure, max_exposure, default_exposure) = self._camera.get_ExpTimeRange()
        return min_exposure / 1000.0, max_exposure / 1000.0  # us -> ms

    @staticmethod
    def _user_gain_to_toupcam(user_gain):
        """
        0-40 is the valid user range.  This must map to 100-10000 in toupcam
        """
        return int(100 * (10 ** (user_gain / 20)))

    @staticmethod
    def _toupcam_gain_to_user(toupcam_gain):
        return 20 * math.log10(toupcam_gain / 100)

    def set_analog_gain(self, analog_gain):
        gain_range = self.get_gain_range()

        clamped_gain = max(gain_range.min_gain, min(analog_gain, gain_range.max_gain))

        if clamped_gain != analog_gain:
            self._log.warning(
                f"Requested {analog_gain=} is outside the range {gain_range.min_gain} to {gain_range.max_gain}"
            )

        # for touptek cameras gain is 100-10000 (for 1x - 100x)
        self._log.info(f"Trying to set analog gain = {clamped_gain}")
        self._camera.put_ExpoAGain(self._user_gain_to_toupcam(clamped_gain))

    def _raw_set_pixel_format(self, pixel_format: CameraPixelFormat):
        if self.get_frame_format() == CameraFrameFormat.RAW:
            # Setting BITDEPTH below also takes the camera out of RAW12PACK (to RAW8 or RAW16).  Don't set
            # PIXEL_FORMAT to RAW12 for that: the ITR10CMOS26000KMA only supports RAW8, RAW16 and RAW12PACK.
            if pixel_format == CameraPixelFormat.MONO12PACKED:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_PIXEL_FORMAT, toupcam.TOUPCAM_PIXELFORMAT_RAW12PACK)
            elif pixel_format == CameraPixelFormat.MONO8:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_BITDEPTH, 0)
            elif pixel_format == CameraPixelFormat.MONO12:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_BITDEPTH, 1)
            elif pixel_format == CameraPixelFormat.MONO14:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_BITDEPTH, 1)
            elif pixel_format == CameraPixelFormat.MONO16:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_BITDEPTH, 1)
            else:
                raise ValueError(f"Unsupported pixel format: {pixel_format=}")
        else:
            # RGB data format
            if pixel_format == CameraPixelFormat.MONO8:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_BITDEPTH, 0)
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_RGB, 3)  # for monochrome camera only
            elif pixel_format == CameraPixelFormat.MONO12:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_BITDEPTH, 1)
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_RGB, 4)  # for monochrome camera only
            elif pixel_format == CameraPixelFormat.MONO14:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_BITDEPTH, 1)
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_RGB, 4)  # for monochrome camera only
            elif pixel_format == CameraPixelFormat.MONO16:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_BITDEPTH, 1)
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_RGB, 4)  # for monochrome camera only
            elif pixel_format == CameraPixelFormat.RGB24:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_BITDEPTH, 0)
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_RGB, 0)
            elif pixel_format == CameraPixelFormat.RGB32:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_BITDEPTH, 0)
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_RGB, 2)
            elif pixel_format == CameraPixelFormat.RGB48:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_BITDEPTH, 1)
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_RGB, 1)
            else:
                raise ValueError(f"Unsupported pixel format: {pixel_format=}")

        # NOTE(imo): Ideally we'd query pixel_format from the device instead of storing the state here, but it's
        # impossible to do so - the settings for a particular depth are not unique.  EG MONO12 and MONO14 both
        # have the same settings.  I'm not sure how this works?  But just store the pixel format here...
        self._pixel_format = pixel_format

    def set_pixel_format(self, pixel_format: CameraPixelFormat):
        with self._pause_streaming():
            self._change_pixel_format(self._delivered_format(pixel_format))
        self._update_internal_settings()

    def get_pixel_format(self) -> CameraPixelFormat:
        """The format the sensor delivers at the current binning (see _DELIVERED_PIXEL_FORMAT).

        Setting a format picks the SDK mode, 8-bit or 16-bit container; requesting MONO16 on a sensor that
        only fills 12 bits when binned yields MONO12, and the same request unbinned yields MONO16.
        """
        return self._pixel_format

    def get_available_pixel_formats(self) -> Sequence[CameraPixelFormat]:
        """8-bit, plus what the sensor delivers above 8 bits at the current binning."""
        delivered = self._model_delivers(self._binning)
        if delivered is not None:
            above_8_bit = [delivered]
        else:  # unverified sensor: any of these labels may be what it delivers, so keep them all selectable
            above_8_bit = [CameraPixelFormat.MONO12, CameraPixelFormat.MONO14, CameraPixelFormat.MONO16]
        formats = [CameraPixelFormat.MONO8, *above_8_bit]
        if self.get_frame_format() == CameraFrameFormat.RGB:
            formats += [CameraPixelFormat.RGB24, CameraPixelFormat.RGB32, CameraPixelFormat.RGB48]
        return formats

    def _model_delivers(self, binning: Tuple[int, int]) -> Optional[CameraPixelFormat]:
        """The one mono format above 8 bits this model delivers at ``binning``, or None for an unverified model
        (see _DELIVERED_PIXEL_FORMAT)."""
        depths = _DELIVERED_PIXEL_FORMAT.get(self._config.camera_model)
        if depths is None:
            return None
        return depths[0] if binning == (1, 1) else depths[1]

    def _delivered_format(
        self, requested: CameraPixelFormat, binning: Optional[Tuple[int, int]] = None
    ) -> CameraPixelFormat:
        """The format to run the camera in for ``requested`` at ``binning`` (the current binning by default).

        On a listed model every mono request above 8 bits becomes the one format the sensor delivers there, so
        this picks the SDK mode as well as the label (eg: on the ITR10CMOS26000KMA 12-bit is the packed mode
        unbinned and the 16-bit mode binned).
        """
        if binning is None:
            binning = self._binning
        delivered = self._model_delivers(binning)
        if delivered is None or requested.bit_depth == 8 or CameraPixelFormat.is_color_format(requested):
            return requested
        if delivered != requested:
            self._log.info(f"Camera delivers {delivered.name} data at binning {binning} (was {requested.name})")
        return delivered

    def set_auto_exposure(self, enabled: bool):
        try:
            self._camera.put_AutoExpoEnable(enabled)
        except toupcam.HRESULTException as ex:
            self._log.exception("Unable to set auto exposure: " + repr(ex))
            raise

    def _raw_set_frame_format(self, data_format: CameraFrameFormat):
        if data_format == CameraFrameFormat.RGB:
            self._camera.put_Option(
                toupcam.TOUPCAM_OPTION_RAW, ToupcamCamera.TOUPCAM_OPTION_RAW_RGB_VAL
            )  # 0 is RGB mode, 1 is RAW mode
        elif data_format == CameraFrameFormat.RAW:
            self._camera.put_Option(
                toupcam.TOUPCAM_OPTION_RAW, ToupcamCamera.TOUPCAM_OPTION_RAW_RAW_VAL
            )  # 1 is RAW mode, 0 is RGB mode

    def set_frame_format(self, data_format: CameraFrameFormat):
        with self._pause_streaming():
            self._raw_set_frame_format(data_format)
        self._update_internal_settings()

    def get_frame_format(self) -> CameraFrameFormat:
        camera_val = self._camera.get_Option(toupcam.TOUPCAM_OPTION_RAW)

        if camera_val == ToupcamCamera.TOUPCAM_OPTION_RAW_RAW_VAL:
            return CameraFrameFormat.RAW
        elif camera_val == ToupcamCamera.TOUPCAM_OPTION_RAW_RGB_VAL:
            return CameraFrameFormat.RGB
        else:
            raise ValueError(f"Camera returned unknown frame format: value={camera_val}")

    def set_binning(self, binning_factor_x: int, binning_factor_y: int):
        with self._pause_streaming():
            if (binning_factor_x, binning_factor_y) not in self._capabilities.binning_to_resolution:
                raise ValueError(f"Binning ({binning_factor_x},{binning_factor_y}) not supported by camera")
            width, height = self._capabilities.binning_to_resolution[(binning_factor_x, binning_factor_y)]
            old_format = self._pixel_format
            new_format = self._delivered_format(old_format, (binning_factor_x, binning_factor_y))
            # MONO12PACKED only works at 1x1, so leave it before resizing and enter it after.
            if old_format == CameraPixelFormat.MONO12PACKED and new_format != old_format:
                self._change_pixel_format(new_format)
            self._raw_set_resolution(width, height)
            if new_format == CameraPixelFormat.MONO12PACKED and new_format != old_format:
                self._change_pixel_format(new_format)
            self._pixel_format = new_format
            self._binning = (binning_factor_x, binning_factor_y)
            self._log.debug(f"Setting binning to {binning_factor_x},{binning_factor_y} -> {width},{height}")

            # We will disable hardware cropping until hardware trigger issue is resolved.
            # old_binning = self._binning
            # self._binning = (binning_factor_x, binning_factor_y)
            # old_roi = self.get_region_of_interest()

        # new_roi = AbstractCamera.calculate_new_roi_for_binning(old_binning, old_roi, self._binning)
        # self._log.debug(f"Changing roi from {old_roi=} to {new_roi=} to keep FOV the same after resolution change.")
        # self.set_region_of_interest(*new_roi)

        self._update_internal_settings()

    def _raw_set_resolution(self, width, height):
        try:
            self._camera.put_Size(width, height)
        except toupcam.HRESULTException as ex:
            err_type = hresult_checker(ex, "E_INVALIDARG", "E_BUSY", "E_ACCESDENIED", "E_UNEXPECTED")
            if err_type == "E_INVALIDARG":
                self._log.exception(f"Resolution ({width},{height}) not supported by camera")
            else:
                self._log.exception(f"Resolution cannot be set due to error: " + err_type)
            raise

    def get_temperature(self):
        try:
            return self._camera.get_Temperature() / 10
        except toupcam.HRESULTException as ex:
            error_type = hresult_checker(ex)
            self._log.exception("Could not get temperature, error: " + error_type)
            raise

    def set_temperature(self, temperature):
        try:
            self._camera.put_Temperature(int(temperature * 10))
        except toupcam.HRESULTException as ex:
            error_type = hresult_checker(ex)
            self._log.exception("Unable to set temperature: " + error_type)
            raise

    def _set_fan_speed(self, speed):
        try:
            self._camera.put_Option(toupcam.TOUPCAM_OPTION_FAN, speed)
        except toupcam.HRESULTException as ex:
            error_type = hresult_checker(ex)
            self._log.exception("Unable to set fan speed: " + error_type)
            raise

    def _set_trigger_width_mode(self):
        self._camera.IoControl(1, toupcam.TOUPCAM_IOCONTROLTYPE_SET_PWMSOURCE, 1)  # set PWM source to GPIO0
        self._camera.IoControl(1, toupcam.TOUPCAM_IOCONTROLTYPE_SET_TRIGGERSOURCE, 4)  # trigger source to PWM

    def _set_gain_mode(self, mode):
        if mode == "LCG":
            self._camera.put_Option(toupcam.TOUPCAM_OPTION_CG, 0)
        elif mode == "HCG":
            self._camera.put_Option(toupcam.TOUPCAM_OPTION_CG, 1)
        elif mode == "HDR":
            self._camera.put_Option(toupcam.TOUPCAM_OPTION_CG, 2)

    def _send_trigger_imp(self, illumination_time: Optional[float] = None):
        if self.get_acquisition_mode() == CameraAcquisitionMode.HARDWARE_TRIGGER and not self._hw_trigger_fn:
            raise RuntimeError("In HARDWARE_TRIGGER mode, but no hw trigger function given.")

        if not self.get_ready_for_trigger():
            raise RuntimeError(
                f"Requested trigger too early (last trigger was {time.time() - self._last_trigger_timestamp} [s] ago), refusing."
            )

        if self.get_acquisition_mode() == CameraAcquisitionMode.HARDWARE_TRIGGER:
            self._log.debug(f"Sending hardware trigger with {illumination_time=}")
            self._hw_trigger_fn(illumination_time)
        elif self.get_acquisition_mode() == CameraAcquisitionMode.SOFTWARE_TRIGGER:
            self._log.debug("Sending software trigger..")
            self._camera.Trigger(1)

        self._last_trigger_timestamp = time.time()
        self._trigger_sent = True

    def _get_ready_for_trigger_imp(self) -> bool:
        # TODO(imo): Should we pass in the timeout?  This might be fine since it's calculated based on the exposure time.
        # The stored exposure time, not the SDK's: this runs on the live trigger thread and must not touch the SDK.
        trigger_timeout_s = 1.5 * self._exposure_time / 1000 * 1.02 + 4
        trigger_age = time.time() - self._last_trigger_timestamp
        trigger_too_old = trigger_age > trigger_timeout_s
        trigger_sent = self._trigger_sent
        if trigger_sent and trigger_too_old:
            self._log.warning(
                f"Previous software trigger timed out after {trigger_timeout_s} [s]. Assuming it failed and allowing re-trigger."
            )
            self._trigger_sent = False
        elif trigger_sent:
            return False
        return True

    def _stop_exposure(self):
        if self.get_is_streaming() and self._trigger_sent == True:
            self._camera.Trigger(0)
            self._trigger_sent = False
        else:
            pass

    def _global_reset_active(self) -> bool:
        """True while the camera has confirmed LEVEL trigger + global reset.

        The driver's own record of the read-back, not the setting plus the trigger option: after a setup the
        camera refused, those two would still say global reset. With the opt-in off it is never set.
        """
        return self._global_reset_verified

    def _check_opt_in_support(self):
        """Refuse to open a camera that cannot do what an enabled opt-in needs, naming the setting to turn off.

        Called from __init__ after _configure_camera, whose first global reset write found out whether the
        option is supported, so a machine configured for a capability its camera lacks fails at startup rather
        than at its first hardware trigger switch. With both opt-ins off it asks the camera nothing.
        """
        if control._def.use_level_trigger_global_reset() and not self._global_reset_supported:
            raise CameraError(
                "This camera does not support global reset mode (TOUPCAM_OPTION_GLOBAL_RESET_MODE), which "
                "HARDWARE_TRIGGER_GLOBAL_RESET needs. Turn off HARDWARE_TRIGGER_GLOBAL_RESET."
            )
        if control._def.CAMERA_TRIGGER_READY_OUTPUT:
            try:
                supported = self._camera.IoControl(_GPIO1_IO_LINE, toupcam.TOUPCAM_IOCONTROLTYPE_GET_SUPPORTEDMODE, 0)
            except toupcam.HRESULTException as ex:
                raise CameraError(
                    "This camera did not say whether GPIO1 can be an output "
                    f"({control.toupcam_exceptions.explain(ex)}), which CAMERA_TRIGGER_READY_OUTPUT needs. "
                    "Turn off CAMERA_TRIGGER_READY_OUTPUT."
                ) from ex
            if not supported & _IO_SUPPORTS_OUTPUT:
                raise CameraError(
                    f"This camera's GPIO1 cannot be an output (supported mode {supported:#x}), which "
                    "CAMERA_TRIGGER_READY_OUTPUT needs. Turn off CAMERA_TRIGGER_READY_OUTPUT."
                )

    def _configure_hardware_trigger_or_restore(self, previous_mode: CameraAcquisitionMode):
        """Configure hardware trigger mode with an opt-in on; if any of it fails, put the camera back in
        `previous_mode`.

        Called with the trigger option already set to hardware. Left there after a failed setup, the camera
        would take triggers with timing it never confirmed, so the error is raised only once the trigger
        option, the global reset option and the exposure are as they were for `previous_mode`.
        """
        try:
            self._configure_trigger_mode(CameraAcquisitionMode.HARDWARE_TRIGGER)
        except Exception as setup_error:
            try:
                self._camera.put_Option(toupcam.TOUPCAM_OPTION_TRIGGER, self._TRIGGER_OPTION[previous_mode])
                # Turns global reset back off if this switch turned it on: it is only on in hardware trigger mode.
                self._set_global_reset(previous_mode)
                # Whichever step above had verified global reset before a later one failed, the sensor is now
                # as it was for previous_mode: unverified, unless that mode is hardware trigger again (the
                # confocal re-arm), where it stayed in global reset and is verified again before the strobe
                # below is derived from it.
                self._global_reset_verified = False
                if previous_mode == CameraAcquisitionMode.HARDWARE_TRIGGER:
                    self._apply_global_reset_mode()
                    # The EDGE-mode IO setup above resets GPIO1's inverter before the ready output is applied; a
                    # failure in between would leave a ready line the controller reads the wrong way round.
                    self._apply_trigger_ready_output()
                self.set_exposure_time(self.get_exposure_time())
            except Exception as rollback_error:
                self._log.error(
                    f"Could not put the camera back in its previous trigger mode: {rollback_error}. "
                    f"Original error: {setup_error}"
                )
            raise

    def _apply_global_reset_mode(self):
        """Verify that the sensor is in global reset mode, or raise.

        Called only from the hardware trigger branch of _configure_trigger_mode, after
        _set_global_reset wrote the option; it is a no-op unless the HARDWARE_TRIGGER_GLOBAL_RESET
        opt-in is on AND the trigger mode is LEVEL (global reset is meaningless with a
        fixed-width EDGE trigger).

        There is deliberately no fallback: if the camera does not confirm the mode, the
        rolling get_strobe_time() below would fire the illumination before the last rows
        have started exposing, which silently ruins the images.
        """
        if not control._def.use_level_trigger_global_reset():
            return

        if not self._global_reset_enabled:
            # _set_global_reset's write was refused: the option is not supported (its log line has the SDK's answer).
            raise CameraError(
                "This camera rejected global reset mode (TOUPCAM_OPTION_GLOBAL_RESET_MODE). "
                "Turn off HARDWARE_TRIGGER_GLOBAL_RESET or use a camera that supports it."
            )
        try:
            read_back = self._camera.get_Option(toupcam.TOUPCAM_OPTION_GLOBAL_RESET_MODE)
        except toupcam.HRESULTException as ex:
            raise CameraError(
                "This camera rejected global reset mode "
                f"(TOUPCAM_OPTION_GLOBAL_RESET_MODE): {control.toupcam_exceptions.explain(ex)}. "
                "Turn off HARDWARE_TRIGGER_GLOBAL_RESET or use a camera that supports it."
            ) from ex

        if read_back != 1:
            raise CameraError(
                "This camera accepted the global reset mode write but reports "
                f"TOUPCAM_OPTION_GLOBAL_RESET_MODE={read_back} instead of 1. "
                "Refusing to acquire with rolling-shutter strobe timing."
            )

        self._global_reset_verified = True
        self._log.info("Camera is in LEVEL trigger + global reset mode.")

    def _apply_trigger_ready_output(self):
        """Drive GPIO1 as the trigger-ready signal ("Frame Trigger Wait"), active low, or raise.

        Called only from the hardware trigger branch of _configure_trigger_mode, and a
        no-op unless the CAMERA_TRIGGER_READY_OUTPUT opt-in is on. Without it the driver
        configures GPIO1 only in EDGE trigger mode; in LEVEL mode -- the one a controller that
        gates on this line needs -- the output is left as it was.

        ACTIVE LOW (inverter on): the controller's ready input is pulled up on the board
        (measured on the new controller: about 4.7 k to 3.3 V), so an unplugged or broken
        cable reads HIGH. HIGH therefore has to mean NOT ready.

        Read back or raise: a line that is not what the controller expects would either stall
        the sequence or let it trigger without waiting for the camera. A model that does not report
        the line (_GPIO1_SETTINGS_NOT_READ_BACK) is set and not asked; a write it refuses still raises.
        """
        if not control._def.CAMERA_TRIGGER_READY_OUTPUT:
            return
        asked = self._config.camera_model not in _GPIO1_SETTINGS_NOT_READ_BACK

        def gpio1(io_type, value=0):
            try:
                return self._camera.IoControl(_GPIO1_IO_LINE, io_type, value)
            except toupcam.HRESULTException as ex:
                raise CameraError(
                    "This camera rejected the trigger-ready output setup on GPIO1: "
                    f"{control.toupcam_exceptions.explain(ex)}. Turn off CAMERA_TRIGGER_READY_OUTPUT "
                    "or use a camera that supports it."
                ) from ex

        # The output mode and inverter only say what an output line drives; a GPIO that is an input drives
        # nothing, and the controller's pulled-up ready input would read NOT ready forever. Direction first.
        gpio1(toupcam.TOUPCAM_IOCONTROLTYPE_SET_GPIODIR, _GPIODIR_OUTPUT)
        if asked:
            direction = gpio1(toupcam.TOUPCAM_IOCONTROLTYPE_GET_GPIODIR)
            if direction != _GPIODIR_OUTPUT:
                raise CameraError(
                    f"This camera reports GPIO1 direction {direction} instead of {_GPIODIR_OUTPUT} (output). "
                    "Refusing to let a controller gate triggers on a line the camera does not drive."
                )

        frame_trigger_wait = 0
        gpio1(toupcam.TOUPCAM_IOCONTROLTYPE_SET_OUTPUTMODE, frame_trigger_wait)
        gpio1(toupcam.TOUPCAM_IOCONTROLTYPE_SET_OUTPUTINVERTER, 1)
        if not asked:
            self._log.info(
                "Camera GPIO1 is set to trigger ready (Frame Trigger Wait), active low. This model does not "
                "report the line's settings, so the camera was not asked to confirm them."
            )
            return
        mode = gpio1(toupcam.TOUPCAM_IOCONTROLTYPE_GET_OUTPUTMODE)
        inverter = gpio1(toupcam.TOUPCAM_IOCONTROLTYPE_GET_OUTPUTINVERTER)

        if mode != frame_trigger_wait:
            raise CameraError(
                f"This camera reports GPIO1 output mode {mode} instead of 0 (Frame Trigger Wait). "
                "Refusing to let a controller gate triggers on a line that is not trigger-ready."
            )
        if inverter != 1:
            raise CameraError(
                f"This camera reports the GPIO1 output inverter as {inverter} instead of 1 (active low). "
                "An unplugged ready cable would read as ready."
            )

        self._log.info("Camera GPIO1 is configured as trigger ready (Frame Trigger Wait), active low.")

    def get_strobe_time(self) -> float:
        if self._global_reset_active():
            # In global reset every row starts exposing at the trigger, so there is no
            # "wait until the last row starts" term: what is left is the camera's own
            # latency between seeing the trigger and starting the exposure.
            #
            # NOTE: trigger_delay_us is derived from the rolling-shutter model in
            # _calculate_strobe_info (it is the SHR/line-length term). It is the best
            # estimate the driver has of that residual latency, but whether it is exactly
            # right in global reset has to be measured on a scope -- see the bench checks.
            return self._strobe_info.trigger_delay_us / 1000.0

        # Use both strobe_time_us and trigger_delay_us here because our notion of "strobe time" is when the
        # last row first starts exposing.  For the toupcam, this happens after trigger delay + strobe time.
        #
        # For software lighting, sleeping get_strobe_time() + get_exposure_time() works.  For hardware triggering,
        # we need to ignore trigger_delay_us since the camera itself imposes that delay after it sees the trigger.
        return (self._strobe_info.strobe_time_us + self._strobe_info.trigger_delay_us) / 1000.0

    def set_region_of_interest(self, offset_x: int, offset_y: int, width: int, height: int):
        roi_offset_x = control.utils.truncate_to_interval(offset_x, 2)
        roi_offset_y = control.utils.truncate_to_interval(offset_y, 2)
        roi_width = control.utils.truncate_to_interval(width, 2)
        roi_height = control.utils.truncate_to_interval(height, 2)
        with self._pause_streaming():
            try:
                self._camera.put_Roi(roi_offset_x, roi_offset_y, roi_width, roi_height)
            except toupcam.HRESULTException as ex:
                self._log.exception("ROI bounds invalid, not changing ROI.")

        self._update_internal_settings()

    def get_binning(self) -> Tuple[int, int]:
        return self._binning

    def get_binning_options(self) -> Sequence[Tuple[int, int]]:
        return self._capabilities.binning_to_resolution.keys()

    def get_resolution(self) -> Tuple[int, int]:
        return self._capabilities.binning_to_resolution[self._binning]

    def get_pixel_size_unbinned_um(self) -> float:
        return self.PIXEL_SIZE_UM

    def get_pixel_size_binned_um(self) -> float:
        return (
            self.PIXEL_SIZE_UM * self.get_binning()[0]
        )  # We will use the same binning factor in width and height for now

    def get_analog_gain(self) -> float:
        return self._toupcam_gain_to_user(self._camera.get_ExpoAGain())

    def get_gain_range(self) -> CameraGainRange:
        (min_gain, max_gain, default_gain) = self._camera.get_ExpoAGainRange()
        return CameraGainRange(
            min_gain=self._toupcam_gain_to_user(min_gain), max_gain=self._toupcam_gain_to_user(max_gain), gain_step=0.01
        )

    def read_camera_frame(self):
        # TODO(imo): Seems like the timeout should be something passed in, not hard coded.
        timeout_s = (self.get_exposure_time() / 1000) * 1.02 + 4
        timeout_end_time_s = time.time() + timeout_s
        starting_frame_id = self.get_frame_id()

        while time.time() < timeout_end_time_s:
            if self.get_frame_id() != starting_frame_id:
                return self._current_frame
            time.sleep(0.001)

        self._log.error(f"Timed out after {timeout_s} [s] waiting for a frame.")

        return None

    def get_frame_id(self) -> int:
        return self._current_frame.frame_id if self._current_frame else -1

    def get_white_balance_gains(self) -> Tuple[float, float, float]:
        return self._camera.get_WhiteBalanceGain()

    def set_white_balance_gains(self, red_gain: float, green_gain: float, blue_gain: float):
        self._camera.put_WhiteBalanceGain((red_gain, green_gain, blue_gain))

    def set_auto_white_balance_gains(self) -> Tuple[float, float, float]:
        self._camera.AwbInit()
        return self.get_white_balance_gains()

    def _get_black_level_factor(self):
        """Black level is configured on the 8-bit scale; the SDK takes it on the ADC's scale in 16-bit mode
        (measured on the ITR3CMOS26000KMA: applied in ADC units even when binned frames fill only 12 bits) and
        on the 12-bit scale in the packed 12-bit mode."""
        if self._pixel_format.bit_depth == 8:
            return 1
        if self._pixel_format == CameraPixelFormat.MONO12PACKED:
            return 2 ** (self._pixel_format.bit_depth - 8)
        return 2 ** (self._capabilities.max_bit_depth - 8)

    _COLOR_CHANNELS = {CameraPixelFormat.RGB24: 3, CameraPixelFormat.RGB32: 4, CameraPixelFormat.RGB48: 3}

    def _get_pixel_size_in_bytes(self):
        pixel_format = self._pixel_format
        return ToupcamCamera._COLOR_CHANNELS.get(pixel_format, 1) * (1 if pixel_format.bit_depth == 8 else 2)

    def get_black_level(self) -> float:
        if not self._capabilities.has_black_level:
            raise NotImplementedError("This toupcam does not have black level setting.")

        raw_black_level = self._camera.get_Option(toupcam.TOUPCAM_OPTION_BLACKLEVEL)

        return raw_black_level / self._get_black_level_factor()

    def set_black_level(self, black_level: float):
        if not self._capabilities.has_black_level:
            raise NotImplementedError("This toupcam does not have black level setting.")
        self._black_level = black_level
        raw_black_level = black_level * self._get_black_level_factor()

        try:
            self._camera.put_Option(toupcam.TOUPCAM_OPTION_BLACKLEVEL, raw_black_level)
        except toupcam.HRESULTException as ex:
            print("put blacklevel fail, hr=0x{:x}".format(ex.hr))

    # TOUPCAM_OPTION_TRIGGER value for each acquisition mode.
    _TRIGGER_OPTION = {
        CameraAcquisitionMode.CONTINUOUS: 0,
        CameraAcquisitionMode.SOFTWARE_TRIGGER: 1,
        CameraAcquisitionMode.HARDWARE_TRIGGER: 2,
    }

    def _set_acquisition_mode_imp(self, acquisition_mode: CameraAcquisitionMode):
        if acquisition_mode not in self._TRIGGER_OPTION:
            raise ValueError(f"Do not know how to handle {acquisition_mode=}")
        # The opt-in setup can fail after the trigger option has changed, and then puts this mode back. It is
        # read only when that setup runs, so with both opt-ins off the switch talks to the camera as before.
        opt_in_setup = acquisition_mode == CameraAcquisitionMode.HARDWARE_TRIGGER and (
            control._def.use_level_trigger_global_reset() or control._def.CAMERA_TRIGGER_READY_OUTPUT
        )
        previous_mode = self.get_acquisition_mode() if opt_in_setup else None
        self._camera.put_Option(toupcam.TOUPCAM_OPTION_TRIGGER, self._TRIGGER_OPTION[acquisition_mode])
        # The sensor has left the mode it was verified in (a write the camera refused above leaves it, and the
        # record, as they were); only a global reset read-back sets the record again.
        self._global_reset_verified = False
        if opt_in_setup:
            self._configure_hardware_trigger_or_restore(previous_mode)
        else:
            self._configure_trigger_mode(acquisition_mode)
        # Re-set exposure time to force strobe to get set to the remote.
        self.set_exposure_time(self.get_exposure_time())

    def _configure_trigger_mode(self, acquisition_mode: CameraAcquisitionMode):
        """What a mode switch sets once the trigger option is written: the global reset option and, in hardware
        trigger mode, the IO lines and the opt-in setup."""
        self._set_global_reset(acquisition_mode)

        if acquisition_mode == CameraAcquisitionMode.HARDWARE_TRIGGER:
            if HARDWARE_TRIGGER_MODE == HardwareTriggerMode.LEVEL:
                # With HARDWARE_TRIGGER_GLOBAL_RESET on, a trigger setup the camera refused must not end up
                # verified as a working global-reset mode (the read-back below checks the option only): the
                # error is raised, and the switch rolls back. Without the opt-in it is logged, as it always was.
                fail_loud = control._def.use_level_trigger_global_reset()
                try:
                    self._camera.put_Option(toupcam.TOUPCAM_OPTION_TRIGGER, 2)
                except toupcam.HRESULTException as ex:
                    error_type = hresult_checker(ex)
                    # TODO(imo): Propagate error in some way and handle
                    self._log.error("Unable to set option_trigger to 2: " + error_type)
                    if fail_loud:
                        raise

                try:
                    # set IO controltype to PWM mode
                    self._camera.IoControl(0, toupcam.TOUPCAM_IOCONTROLTYPE_SET_TRIGGERSOURCE, 4)
                    self._camera.IoControl(2, toupcam.TOUPCAM_IOCONTROLTYPE_SET_GPIODIR, 0)
                    self._camera.IoControl(2, toupcam.TOUPCAM_IOCONTROLTYPE_SET_PWMSOURCE, 1)
                except toupcam.HRESULTException as ex:
                    error_type = hresult_checker(ex)
                    # TODO(imo): Propagate error in some way and handle
                    self._log.error("Unable to select trigger source: " + error_type)
                    if fail_loud:
                        raise
            else:
                # select trigger source to GPIO0
                try:
                    self._camera.IoControl(1, toupcam.TOUPCAM_IOCONTROLTYPE_SET_TRIGGERSOURCE, 1)
                except toupcam.HRESULTException as ex:
                    error_type = hresult_checker(ex)
                    self._log.exception("Unable to select trigger source: " + error_type)
                    raise
                # set GPIO1 to trigger wait
                try:
                    self._camera.IoControl(3, toupcam.TOUPCAM_IOCONTROLTYPE_SET_OUTPUTMODE, 0)
                    self._camera.IoControl(3, toupcam.TOUPCAM_IOCONTROLTYPE_SET_OUTPUTINVERTER, 0)
                except toupcam.HRESULTException as ex:
                    error_type = hresult_checker(ex)
                    self._log.exception("Unable to set GPIO1 for trigger ready: " + error_type)
                    raise

            # Before the exposure/strobe refresh in _set_acquisition_mode_imp, so the strobe delay pushed to the
            # microcontroller is the global-reset one and not the rolling-shutter one. No-ops with the opt-ins off.
            self._apply_global_reset_mode()
            self._apply_trigger_ready_output()

    def get_acquisition_mode(self) -> CameraAcquisitionMode:
        trigger_option_value = self._camera.get_Option(toupcam.TOUPCAM_OPTION_TRIGGER)
        if trigger_option_value == 0:
            return CameraAcquisitionMode.CONTINUOUS
        elif trigger_option_value == 1:
            return CameraAcquisitionMode.SOFTWARE_TRIGGER
        elif trigger_option_value == 2:
            return CameraAcquisitionMode.HARDWARE_TRIGGER
        else:
            raise ValueError(f"Received unknown trigger option from toupcam: {trigger_option_value}")

    def get_region_of_interest(self) -> Tuple[int, int, int, int]:
        return self._camera.get_Roi()
