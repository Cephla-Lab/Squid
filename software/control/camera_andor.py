import os
import sys
import threading
import time
from typing import Callable, Dict, Optional, Sequence, Tuple

import numpy as np
import pydantic

import pyAndorSDK3
from pyAndorSDK3 import AndorSDK3

import control.utils
import squid.logging
from control._def import USE_ANDOR_ACTIVE_BLANKING
from squid.abc import AbstractCamera, CameraError
from squid.config import CameraConfig, CameraPixelFormat
from squid.abc import CameraFrame, CameraFrameFormat, CameraGainRange, CameraAcquisitionMode

_log = squid.logging.get_logger(__name__)


def _sdk_library_dir(package_path: str, platform: str = sys.platform) -> str:
    """Where pyAndorSDK3 keeps the SDK3 shared libraries for this platform."""
    return os.path.join(package_path, "libs", "Windows" if platform == "win32" else "Linux", "64")


# pyAndorSDK3 bundles the SDK3 libraries per platform but only finds them once told where to look.
_library_dir = _sdk_library_dir(os.path.dirname(pyAndorSDK3.__file__))
if os.path.isdir(_library_dir):
    pyAndorSDK3.utils.add_library_path(_library_dir)


class AndorCapabilities(pydantic.BaseModel):
    binning_to_resolution: Dict[Tuple[int, int], Tuple[int, int]]
    pixel_size_um: float


class AndorCamera(AbstractCamera):
    # The binning options SDK3 offers on the Zyla family; the resolution of each follows the sensor size.
    BINNING_FACTORS = (1, 2, 3, 4, 8)

    @staticmethod
    def _open(index=None, sn=None) -> Tuple["pyAndorSDK3.Camera", AndorCapabilities]:
        if index is None and sn is None:
            raise ValueError("You must specify one of either index or sn.")
        elif index is not None and sn is not None:
            raise ValueError("You must specify only 1 of index or sn")

        sdk3 = AndorSDK3()

        if sn is not None:
            # TODO: Implement serial number lookup
            raise NotImplementedError("Serial number lookup not yet implemented for Andor cameras")

        if index is None:
            index = 0

        try:
            camera = sdk3.GetCamera(index)
            camera.open()
        except Exception as e:
            raise CameraError(f"Failed to open Andor camera with index={index}: {e}")

        # Capabilities come from the camera, so any SDK3 model with these binning options works
        try:
            width, height = int(camera.SensorWidth), int(camera.SensorHeight)
            pixel_size_um = float(camera.PixelWidth)
            _log.info(
                f"Andor camera: model={camera.CameraModel} serial={camera.SerialNumber} "
                f"sensor={width}x{height} pixel={pixel_size_um} um"
            )
            capabilities = AndorCapabilities(
                binning_to_resolution={(b, b): (width // b, height // b) for b in AndorCamera.BINNING_FACTORS},
                pixel_size_um=pixel_size_um,
            )
            return camera, capabilities
        except Exception as e:
            camera.close()
            raise CameraError(f"Failed to get camera capabilities: {e}")

    def __init__(
        self,
        camera_config: CameraConfig,
        hw_trigger_fn: Optional[Callable[[Optional[float]], bool]],
        hw_set_strobe_delay_ms_fn: Optional[Callable[[float], bool]],
    ):
        super().__init__(camera_config, hw_trigger_fn, hw_set_strobe_delay_ms_fn)

        self._read_thread_lock = threading.Lock()
        self._read_thread: Optional[threading.Thread] = None
        self._read_thread_keep_running = threading.Event()
        self._read_thread_keep_running.clear()
        self._read_thread_wait_period_s = 1.0  # also how long one wait_buffer() blocks
        self._read_thread_running = threading.Event()
        self._read_thread_running.clear()

        # Held across every capture transition (start/stop) and by the read thread from taking a frame
        # out of an SDK buffer through handing the buffer back, so a buffer from a capture that has since
        # been stopped or re-allocated (an ROI change) is never decoded with the new layout or re-queued
        # against the new ImageSizeBytes. Taken after _trigger_lock, before _frame_lock.
        self._capture_lock = threading.Lock()
        self._buffer_ids = set()  # id() of every buffer handed to the SDK for the current capture
        self._acquisition_started = False  # AcquisitionStart has run and no stop has succeeded since
        self._frame_lock = threading.Lock()
        self._current_frame: Optional[CameraFrame] = None
        self._last_trigger_timestamp = 0
        # The time of a software trigger, until the next read_camera_frame(): see the late reader there.
        self._unread_software_trigger_time: Optional[float] = None
        # (frame id, time) of the moment the current frame came in from the SDK, written with the frame. Not
        # CameraFrame.timestamp, which is taken when the frame is published, after its processing.
        # This time and the trigger's are time.perf_counter()'s, which only runs forward: the computer's clock
        # (time.time()) can be set back, and a frame from before a trigger would then count as later than it.
        self._current_frame_received: Optional[Tuple[int, float]] = None
        self._trigger_sent = threading.Event()

        camera, capabilities = AndorCamera._open(index=0)

        self._camera = camera
        self._capabilities: AndorCapabilities = capabilities
        self._is_streaming = threading.Event()

        # Andor specific properties
        self._strobe_delay_us: Optional[float] = None
        self._buffer_queue = []
        self._aoi_layout: Optional[Tuple[int, int, int]] = None  # (height, width, stride bytes) while streaming

        # We store exposure time so we don't need to worry about backing out strobe time
        self._exposure_time_ms: float = 20

        # Initialize camera settings
        self._initialize_camera()
        self.set_exposure_time(self._exposure_time_ms)

    def _initialize_camera(self):
        if self._camera is None:
            return

        # Get exposure time limits
        try:
            self.EXPOSURE_TIME_MS_MIN = self._camera.min_ExposureTime * 1000  # convert to ms
            self.EXPOSURE_TIME_MS_MAX = self._camera.max_ExposureTime * 1000  # convert to ms
            self._log.info(f"Exposure limits: min={self.EXPOSURE_TIME_MS_MIN}ms, max={self.EXPOSURE_TIME_MS_MAX}ms")
        except Exception as e:
            self._log.error(f"Could not determine exposure time limits: {e}")
            self.EXPOSURE_TIME_MS_MIN = 0.01
            self.EXPOSURE_TIME_MS_MAX = 30000.0

        self.set_exposure_time(self._exposure_time_ms)
        self.set_pixel_format(self._config.default_pixel_format)
        self.set_binning(*self._config.default_binning)
        roi = self._config.default_roi
        if roi and all(value is not None for value in roi):
            self.set_region_of_interest(*roi)
        if USE_ANDOR_ACTIVE_BLANKING:
            # AUX OUT high only while every row is exposing, so the laser is blanked during readout. The camera
            # half of active blanking: needed with two Andor cameras on the Dragonfly, harmless with one.
            self._camera.AuxiliaryOutSource = "FireAll"

    def close(self):
        self._cleanup_read_thread()
        self._is_streaming.clear()
        if self._acquisition_started:  # also after a stop_streaming() whose AcquisitionStop failed
            self._stop_capture()

        if self._camera is not None:
            self._camera.close()
            self._camera = None

    def _allocate_read_buffers(self, count=2):
        """Allocate buffers for the Andor camera. The caller must hold _capture_lock."""
        try:
            # The AOI cannot change while streaming (every setter pauses it), so capture its layout once
            self._aoi_layout = (int(self._camera.AOIHeight), int(self._camera.AOIWidth), int(self._camera.AOIStride))
            img_size = self._camera.ImageSizeBytes
            self._buffer_queue = []
            for _ in range(count):
                buf = np.empty((img_size,), dtype="B")
                self._camera.queue(buf, img_size)
                self._buffer_queue.append(buf)  # Keep reference to avoid GC
            self._buffer_ids = {id(buf) for buf in self._buffer_queue}
            return True
        except Exception as e:
            self._log.error(f"Failed to allocate buffers: {e}")
            return False

    def _frame_from_buffer(self, buffer) -> np.ndarray:
        """The AOI as a (height, width) uint16 copy; SDK3 may pad each row out to AOIStride bytes."""
        height, width, stride = self._aoi_layout
        rows = np.frombuffer(buffer, dtype=np.uint8, count=height * stride).reshape(height, stride)
        return rows[:, : width * 2].copy().view("<u2")

    def _take_frame(self, buffer) -> Optional[np.ndarray]:
        """Copy the frame out of an SDK buffer and hand the buffer back, or drop it.

        Dropped when the buffer is not part of the current capture: the reader was holding it while
        the capture was stopped or re-allocated, so neither the current layout nor ImageSizeBytes
        apply to it.
        """
        with self._capture_lock:
            if not self._is_streaming.is_set() or id(buffer) not in self._buffer_ids:
                self._log.debug("Dropping a buffer that is not part of the current capture.")
                return None
            img = self._frame_from_buffer(buffer)
            self._camera.queue(buffer, self._camera.ImageSizeBytes)
            return img

    def _read_frames_when_available(self):
        self._log.info("Starting Andor read thread.")
        self._read_thread_running.set()

        while self._read_thread_keep_running.is_set():
            try:
                try:
                    # Wait for frame with timeout
                    acq = self._camera.wait_buffer(int(self._read_thread_wait_period_s * 1000))
                    # When the frame came in: before the camera is taken as ready for the next trigger, and before
                    # the frame is processed (see the late reader in read_camera_frame).
                    received_time = time.perf_counter()

                    # Copy the frame out before the buffer goes back to the SDK, which may write into it at once
                    img = self._take_frame(acq._np_data)
                    if img is None:
                        continue

                    self._trigger_sent.clear()

                    processed_frame = self._process_raw_frame(img)

                    with self._frame_lock:
                        camera_frame = CameraFrame(
                            frame_id=self._current_frame.frame_id + 1 if self._current_frame else 1,
                            timestamp=time.time(),
                            frame=processed_frame,
                            frame_format=self.get_frame_format(),
                            frame_pixel_format=self.get_pixel_format(),
                        )
                        self._current_frame = camera_frame
                        self._current_frame_received = (camera_frame.frame_id, received_time)

                    # Send frame to callbacks
                    self._propogate_frame(camera_frame)

                except Exception as e:
                    # Timeout is normal, don't log
                    if "timeout" not in str(e).lower():
                        self._log.debug(f"Frame read error: {e}")
                    time.sleep(0.001)

            except Exception as e:
                self._log.exception("Exception in read loop, ignoring and trying to continue.")
                time.sleep(0.01)

        self._read_thread_running.clear()

    def set_exposure_time(self, exposure_time_ms: float):
        camera_exposure_time_s = exposure_time_ms / 1000.0

        if self.get_acquisition_mode() == CameraAcquisitionMode.HARDWARE_TRIGGER:
            strobe_time_ms = self.get_strobe_time()
            camera_exposure_time_s += strobe_time_ms / 1000.0
            if self._hw_set_strobe_delay_ms_fn:
                self._log.debug(f"Setting hw strobe time to {strobe_time_ms} [ms]")
                self._hw_set_strobe_delay_ms_fn(strobe_time_ms)

        try:
            self._camera.ExposureTime = camera_exposure_time_s
            self._exposure_time_ms = exposure_time_ms
            self._trigger_sent.clear()
            return True
        except Exception as e:
            raise CameraError(f"Failed to set exposure time to {exposure_time_ms}ms: {e}")

    def get_exposure_time(self) -> float:
        return self._exposure_time_ms

    def get_exposure_limits(self) -> Tuple[float, float]:
        return self.EXPOSURE_TIME_MS_MIN, self.EXPOSURE_TIME_MS_MAX

    def get_strobe_time(self) -> float:
        if self._strobe_delay_us is None:
            return 0.0
        return self._strobe_delay_us / 1000.0  # Convert to ms

    def _calculate_strobe_delay(self):
        """The rolling shutter's sweep over the AOI. In hardware trigger mode the light waits this long after the
        trigger, until every row is exposing, and the camera's exposure is this much longer than the light's."""
        sweep_us = self._readout_sweep_us()
        if sweep_us is not None:
            self._strobe_delay_us = int(sweep_us)
            self._log.info(f"Readout sweep (strobe delay): {self._strobe_delay_us} us")

    def _readout_sweep_us(self) -> Optional[float]:
        try:
            # The default readout modes ("Centre Out Simultaneous" on a Zyla) read the two sensor halves at once,
            # so the sweep is half the rows' worth, not all of them. ReadoutTime follows the AOI and the readout
            # rate (Zyla 4.2 PLUS, full frame: 24.6 ms at 100 MHz, 9.8 ms at 270 MHz).
            if "Simultaneous" in self._camera.SensorReadoutMode:
                return self._camera.ReadoutTime * 1e6
        except Exception as e:
            self._log.debug(f"Readout mode or time unavailable ({e}); counting the sweep row by row")
        try:
            # A sequential readout sweeps the AOI's rows one after another. ReadoutTime still reports the
            # simultaneous time in these modes (the frame rate halves, ReadoutTime stays), so count rows instead.
            return 1e6 / self._camera.LineScanSpeed * int(self._camera.AOIHeight)
        except Exception as e:
            self._log.error(f"Could not determine the readout time: {e}")
            return None

    def set_frame_format(self, frame_format: CameraFrameFormat):
        if frame_format != CameraFrameFormat.RAW:
            raise ValueError("Only the RAW frame format is supported by this camera.")
        return True

    def get_frame_format(self) -> CameraFrameFormat:
        return CameraFrameFormat.RAW

    _PIXEL_FORMAT_TO_GAIN_MODE = {
        CameraPixelFormat.MONO12: "12-bit (low noise)",
        CameraPixelFormat.MONO16: "16-bit (low noise & high well capacity)",
    }

    _PIXEL_FORMAT_TO_ANDOR_FORMAT = {
        CameraPixelFormat.MONO12: "Mono12",
        CameraPixelFormat.MONO16: "Mono16",
    }

    def set_pixel_format(self, pixel_format: CameraPixelFormat):
        if isinstance(pixel_format, str):
            try:
                pixel_format = CameraPixelFormat(pixel_format)
            except ValueError:
                raise ValueError(f"Unknown or unsupported pixel format={pixel_format}")

        if pixel_format not in self._PIXEL_FORMAT_TO_GAIN_MODE:
            raise ValueError(f"Pixel format {pixel_format} is not supported by this camera.")

        with self._pause_streaming():
            try:
                self._camera.SimplePreAmpGainControl = self._PIXEL_FORMAT_TO_GAIN_MODE[pixel_format]
                # PixelEncoding will be set automatically based on SimplePreAmpGainControl, but to make sure we are
                # using the "Mono12" instead of "Mono12Packed" or other formats, it may be safer to set it explicitly
                self._camera.PixelEncoding = self._PIXEL_FORMAT_TO_ANDOR_FORMAT[pixel_format]

                self._calculate_strobe_delay()

                # Update exposure time if in hardware trigger mode
                if self.get_acquisition_mode() == CameraAcquisitionMode.HARDWARE_TRIGGER:
                    self.set_exposure_time(self._exposure_time_ms)

            except Exception as e:
                raise CameraError(f"Failed to set pixel format to {pixel_format}: {e}")

    def get_pixel_format(self) -> CameraPixelFormat:
        try:
            andor_format = self._camera.PixelEncoding
            _andor_to_pixel = {v: k for (k, v) in self._PIXEL_FORMAT_TO_ANDOR_FORMAT.items()}

            return _andor_to_pixel[andor_format]
        except Exception:
            raise CameraError("Could not determine pixel format")

    def get_available_pixel_formats(self) -> Sequence[CameraPixelFormat]:
        return list(self._PIXEL_FORMAT_TO_ANDOR_FORMAT.keys())

    def get_resolution(self) -> Tuple[int, int]:
        return self._capabilities.binning_to_resolution[self.get_binning()]

    def set_binning(self, binning_factor_x: int, binning_factor_y: int):
        if (binning_factor_x, binning_factor_y) not in self._capabilities.binning_to_resolution:
            raise ValueError(f"Binning {binning_factor_x}x{binning_factor_y} is not supported by this camera.")
        with self._pause_streaming():
            try:
                self._camera.AOIBinning = f"{binning_factor_x}x{binning_factor_y}"
                self._calculate_strobe_delay()
            except Exception as e:
                raise CameraError(f"Failed to set binning to {binning_factor_x}x{binning_factor_y}: {e}")

    def get_binning(self) -> Tuple[int, int]:
        try:
            binning = self._camera.AOIBinning
            binning_x, binning_y = binning.split("x")
            return (int(binning_x), int(binning_y))
        except Exception:
            raise CameraError("Could not determine binning")

    def get_binning_options(self) -> Sequence[Tuple[int, int]]:
        return list(self._capabilities.binning_to_resolution.keys())

    def get_pixel_size_unbinned_um(self) -> float:
        return self._capabilities.pixel_size_um

    def get_pixel_size_binned_um(self) -> float:
        return self._capabilities.pixel_size_um * self.get_binning()[0]

    def set_analog_gain(self, analog_gain: float):
        raise NotImplementedError("Analog gain is not implemented for this camera.")

    def get_analog_gain(self) -> float:
        raise NotImplementedError("Analog gain is not implemented for this camera.")

    def get_gain_range(self) -> CameraGainRange:
        raise NotImplementedError("Analog gain is not implemented for this camera.")

    def _ensure_read_thread_running(self):
        with self._read_thread_lock:
            if self._read_thread is not None and self._read_thread_running.is_set():
                self._log.debug("Read thread exists and thread is marked as running.")
                return True

            elif self._read_thread is not None:
                self._log.warning("Read thread already exists, but not marked as running. Still attempting start.")

            self._read_thread = threading.Thread(target=self._read_frames_when_available, daemon=True)
            self._read_thread_keep_running.set()
            self._read_thread.start()

    def start_streaming(self):
        if self._is_streaming.is_set():
            self._log.debug("Already streaming, start_streaming is noop")
            return True

        try:
            with self._capture_lock:
                if not self._allocate_read_buffers():
                    raise CameraError("Failed to allocate read buffers")
                self._camera.AcquisitionStart()
                self._acquisition_started = True
                self._is_streaming.set()
            self._trigger_sent.clear()
            self._ensure_read_thread_running()
            self._log.info("Andor camera started streaming")
            return True
        except Exception as e:
            self._log.error(f"Failed to start streaming: {e}")
            self._is_streaming.clear()
            return False

    def _cleanup_read_thread(self):
        self._log.debug("Cleaning up read thread.")
        with self._read_thread_lock:
            if self._read_thread is None:
                self._log.warning("No read thread, already not running?")
                return True

            self._read_thread_keep_running.clear()
            self._read_thread.join(1.1 * self._read_thread_wait_period_s)

            success = not self._read_thread.is_alive()
            if not success:
                self._log.warning("Read thread refused to exit!")

            self._read_thread = None
            self._read_thread_running.clear()

    def _stop_capture(self) -> bool:
        """Stop acquisition and drop the capture's buffers; the reader cannot requeue into it meanwhile."""
        with self._capture_lock:
            self._buffer_ids = set()
            self._buffer_queue = []
            try:
                self._camera.AcquisitionStop()
                self._camera.flush()
                self._acquisition_started = False
                return True
            except Exception as e:
                self._log.error(f"Error stopping streaming: {e}")
                return False

    def stop_streaming(self):
        if not self._is_streaming.is_set():
            self._log.debug("Already stopped, stop_streaming is noop")
            return
        # Clear the flag before tearing down capture so get_ready_for_trigger()
        # reports not-ready for the whole teardown, not just after it. A failed
        # AcquisitionStop is retried by close() (_acquisition_started stays set).
        self._is_streaming.clear()
        # Every settings change that restarts the stream, a change of acquisition mode included, comes through here.
        self._unread_software_trigger_time = None
        if self._stop_capture():
            self._log.info("Andor camera stopped streaming")
        self._trigger_sent.clear()

    def get_is_streaming(self):
        return self._is_streaming.is_set()

    def read_camera_frame(self) -> Optional[CameraFrame]:
        # When this read began, on the clock of the trigger and frame times. How late the read is, for the late reader
        # below, is counted to here and not to the moment of the comparison: the steps in between can take a while.
        read_entry_time = time.perf_counter()
        if not self.get_is_streaming():
            self._log.error("Cannot read camera frame when not streaming.")
            return None

        if not self._read_thread_running.is_set():
            self._log.error("Fatal camera error: read thread not running!")
            return None

        # One view of the last software trigger and of the frame for the whole read: a trigger sent from another
        # thread meanwhile, with its later time, never makes an earlier frame count as just triggered.
        software_trigger_time = self._unread_software_trigger_time
        self._unread_software_trigger_time = None
        cached_frame, cached_frame_received_time = self._current_frame_and_its_received_time()
        timeout_s = (1.04 * self.get_total_frame_time() + 1000) / 1000.0

        # The late reader: a caller that was held up after send_trigger() can get here after its frame. In software
        # trigger mode only send_trigger() makes the camera expose, so that frame is the one the caller asked for,
        # and no other is coming: waiting for the next frame would time out with the frame in hand. It is taken by
        # the first read after the trigger only, and only within the time that read would have waited for it.
        # Hardware triggers also reach the camera straight from the microcontroller (contrast AF), unseen here, so
        # in that mode a frame that is already here cannot be told from an earlier trigger's: the read waits.
        # The frame must have come in later than the trigger was sent, not merely as late. It is judged by the time
        # it came in, not by the time in the frame: that one is taken after the processing, when the next trigger
        # can already be out. Both times are read from a clock that only runs forward.
        if (
            software_trigger_time is not None
            and cached_frame_received_time is not None
            and cached_frame_received_time > software_trigger_time
            and read_entry_time - software_trigger_time <= timeout_s
        ):
            # The frame can be that of a trigger sent from another thread since this read began as well.
            self._end_claim_on_frame_received_at(cached_frame_received_time)
            return cached_frame

        starting_id = cached_frame.frame_id if cached_frame else -1
        timeout_time_s = time.time() + timeout_s

        while self.get_frame_id() == starting_id:
            if time.time() > timeout_time_s:
                self._log.warning(f"Timed out after waiting {timeout_s}s for frame (starting_id={starting_id})")
                return None
            time.sleep(0.001)

        frame, frame_received_time = self._current_frame_and_its_received_time()
        self._end_claim_on_frame_received_at(frame_received_time)
        return frame

    def _end_claim_on_frame_received_at(self, frame_received_time: Optional[float]) -> None:
        """For a read that is about to return a frame: ends the claim of a software trigger on that frame. A trigger
        sent from another thread during the read (while it waited, or between its look at the last trigger and its
        look at the frame) still has its claim, and the frame is that trigger's if it came in later than the trigger:
        the claim ends here, or the next read would be given the same frame once more. The claim of a trigger sent
        after the frame came in stays."""
        # No lock around the check and the clearing, because send_trigger() must never wait for a read: a trigger
        # sent between the two loses its claim, and a late read after it waits for the next frame, as every read did
        # before. It is never given a wrong frame.
        unread_software_trigger_time = self._unread_software_trigger_time
        if (
            unread_software_trigger_time is not None
            and frame_received_time is not None
            and frame_received_time > unread_software_trigger_time
        ):
            self._unread_software_trigger_time = None

    def _current_frame_and_its_received_time(self) -> Tuple[Optional[CameraFrame], Optional[float]]:
        """The current frame and the time it came in from the SDK, as one view. No time when the record is of
        another frame: such a frame is not known to be later than any trigger."""
        with self._frame_lock:
            frame = self._current_frame
            received = self._current_frame_received
        if frame is None or received is None or received[0] != frame.frame_id:
            return frame, None
        return frame, received[1]

    def get_frame_id(self) -> int:
        with self._frame_lock:
            return self._current_frame.frame_id if self._current_frame else -1

    def get_white_balance_gains(self) -> Tuple[float, float, float]:
        raise NotImplementedError("White Balance Gains not implemented for the Andor driver.")

    def set_white_balance_gains(self, red_gain: float, green_gain: float, blue_gain: float):
        raise NotImplementedError("White Balance Gains not implemented for the Andor driver.")

    def set_auto_white_balance_gains(self, on: bool) -> Tuple[float, float, float]:
        raise NotImplementedError("White Balance Gains not implemented for the Andor driver.")

    def set_black_level(self, black_level: float):
        raise NotImplementedError("Black levels are not implemented for the Andor driver.")

    def get_black_level(self) -> float:
        raise NotImplementedError("Black levels are not implemented for the Andor driver.")

    def _set_acquisition_mode_imp(self, acquisition_mode: CameraAcquisitionMode):
        with self._pause_streaming():
            try:
                if acquisition_mode == CameraAcquisitionMode.SOFTWARE_TRIGGER:
                    self._camera.CycleMode = "Continuous"
                    self._camera.TriggerMode = "Software"
                elif acquisition_mode == CameraAcquisitionMode.CONTINUOUS:
                    self._camera.CycleMode = "Continuous"
                    self._camera.TriggerMode = "Internal"
                elif acquisition_mode == CameraAcquisitionMode.HARDWARE_TRIGGER:
                    self._camera.CycleMode = "Continuous"
                    self._camera.TriggerMode = "External"
                else:
                    raise ValueError(f"Unhandled acquisition_mode={acquisition_mode}")

                self.set_exposure_time(self._exposure_time_ms)

            except Exception as e:
                self._log.error(f"Failed to set acquisition mode to {acquisition_mode}: {e}")
                return False
        return True

    def get_acquisition_mode(self) -> CameraAcquisitionMode:
        try:
            trigger_mode = self._camera.TriggerMode

            if trigger_mode == "External":
                return CameraAcquisitionMode.HARDWARE_TRIGGER
            elif trigger_mode == "Software":
                return CameraAcquisitionMode.SOFTWARE_TRIGGER
            elif trigger_mode == "Internal":
                return CameraAcquisitionMode.CONTINUOUS
            else:
                raise ValueError(f"Unknown Andor trigger mode: {trigger_mode}")
        except Exception:
            # Default to continuous if we can't determine
            return CameraAcquisitionMode.CONTINUOUS

    def _send_trigger_imp(self, illumination_time: Optional[float] = None):
        if self.get_acquisition_mode() == CameraAcquisitionMode.HARDWARE_TRIGGER and not self._hw_trigger_fn:
            raise CameraError("In HARDWARE_TRIGGER mode, but no hw trigger function given.")

        if not self.get_is_streaming():
            raise CameraError("Camera is not streaming, cannot send trigger.")

        if not self.get_ready_for_trigger():
            raise CameraError(
                f"Requested trigger too early (last trigger was {time.time() - self._last_trigger_timestamp}s ago)"
            )

        if self.get_acquisition_mode() == CameraAcquisitionMode.HARDWARE_TRIGGER:
            self._hw_trigger_fn(illumination_time)
        elif self.get_acquisition_mode() == CameraAcquisitionMode.SOFTWARE_TRIGGER:
            # Before the camera gets the trigger: the read thread runs beside this one, and the frame of this
            # trigger must come in at a later time than this one (see the late reader in read_camera_frame).
            self._unread_software_trigger_time = time.perf_counter()
            try:
                self._camera.SoftwareTrigger()
                self._last_trigger_timestamp = time.time()
                self._trigger_sent.set()
                self._log.debug("trigger sent")
            except Exception as e:
                raise CameraError(f"Failed to send software trigger: {e}")

    def _get_ready_for_trigger_imp(self) -> bool:
        # Not ready while streaming is stopped - callers skip and retry instead of
        # triggering into a stopped stream.
        if not self.get_is_streaming():
            return False
        if time.time() - self._last_trigger_timestamp > 1.5 * ((self.get_total_frame_time() + 4) / 1000.0):
            self._trigger_sent.clear()
        return not self._trigger_sent.is_set()

    def _read_aoi(self) -> Tuple[int, int, int, int]:
        camera = self._camera
        return int(camera.AOILeft), int(camera.AOITop), int(camera.AOIWidth), int(camera.AOIHeight)

    def _write_aoi(self, left: int, top: int, width: int, height: int):
        """SDK3 keeps the AOI on the sensor at every step, so park the origin at (1, 1) first: widening an
        off-centre AOI with its origin in place is rejected. Then each size before its origin, as the
        SDK3 manual orders them, so an origin that only fits the new size is accepted."""
        camera = self._camera
        camera.AOILeft = 1
        camera.AOITop = 1
        camera.AOIWidth = width
        camera.AOILeft = left
        camera.AOIHeight = height
        camera.AOITop = top

    def _refresh_timing(self):
        # The readout (strobe) time follows the AOI height; in hardware trigger mode the camera
        # exposure and the MCU strobe delay are derived from it, so re-apply them.
        self._calculate_strobe_delay()
        self.set_exposure_time(self._exposure_time_ms)

    def set_region_of_interest(self, offset_x: int, offset_y: int, width: int, height: int):
        """Offset and size in the current binned pixels, as the GUI derives them from get_resolution().

        SDK3 takes the size in binned pixels and the origin in unbinned sensor pixels, 1-based.
        Trigger lock held across the pause AND the strobe/exposure recalculation, as in Hamamatsu;
        the binning is read under it too, since set_binning changes it under the same lock.
        """
        with self._trigger_lock:
            binning_x, binning_y = self.get_binning()
            requested = (int(offset_x) * binning_x + 1, int(offset_y) * binning_y + 1, int(width), int(height))
            with self._pause_streaming():
                previous = self._read_aoi()
                try:
                    self._write_aoi(*requested)
                except Exception as e:
                    # Leave the camera as it was rather than half-changed, with its timing to match
                    try:
                        self._write_aoi(*previous)
                    except Exception as restore_error:
                        self._log.error(f"Could not restore the previous ROI {previous}: {restore_error}")
                    self._refresh_timing()
                    raise CameraError(
                        f"Failed to set ROI offset=({offset_x}, {offset_y}) size={width}x{height}: {e}"
                    ) from e
                self._refresh_timing()

    def get_region_of_interest(self) -> Tuple[int, int, int, int]:
        binning_x, binning_y = self.get_binning()
        return (
            (int(self._camera.AOILeft) - 1) // binning_x,
            (int(self._camera.AOITop) - 1) // binning_y,
            int(self._camera.AOIWidth),
            int(self._camera.AOIHeight),
        )

    def set_temperature(self, temperature_deg_c: Optional[float]):
        raise NotImplementedError("Temperature control is not implemented for this Andor camera model.")

    def get_temperature(self) -> float:
        try:
            return self._camera.SensorTemperature
        except Exception:
            raise NotImplementedError("Temperature reading is not available for this Andor camera model.")

    def set_temperature_reading_callback(self, func) -> Callable[[float], None]:
        raise NotImplementedError("Temperature reading callback is not supported for this camera.")
