from ctypes import *
import numpy as np
import threading
import time
from typing import Optional, Callable, Sequence, Tuple, Dict

import pydantic

from squid.abc import AbstractCamera, CameraError
from squid.config import CameraConfig, CameraPixelFormat, TucsenCameraModel
from squid.abc import CameraFrame, CameraFrameFormat, CameraAcquisitionMode, CameraGainRange
import squid.logging
from control.TUCam import *
import control.utils
from control._def import *


class Mode400BSIV3(Enum):
    """
    HDR is the default gain mode of 400BSI V3 camera.
    Store setting values for (TUCIDC_IMGMODESELECT, TUCIDP_GLOBALGAIN) here
    Other combinations of image mode and gain mode are possible, but we don't support them yet.
    """

    HDR = (2, 0)  # 16bit
    CMS = (1, 0)  # 12bit
    HIGH_SPEED = (3, 1)  # 11bit


class ModeFL26BW(Enum):
    # TODO: Add support for FL26BW model
    """
    FL26BW modes values are a combination of image mode and binning.
    Store setting values for (TUCIDC_IMGMODESELECT, TUIDC_RESOLUTION) here
    """
    STANDARD = (0, 0)
    LOW_NOISE = (1, 0)
    SENBIN = (0, 1)


class ModeLibra(Enum):
    # TODO: Add support for Libra25 model
    """
    Store setting values for TUIDC_RESOLUTION here.
    Libra25 has two binning modes: Sensitive (2600 x 2048), and Resolution (5200 x 4096).
    Libra22: Sensitive (2048 x 2048), Resolution (4096 x 4096)
    These 4 modes should be available in each of the binning modes as well.
    """
    RESOLUTION = 0
    SENSITIVE = 1


class ModeAries(Enum):
    """
    Aries modes values are a combination of image mode and binning.
    Store setting values for (TUCIDC_IMGMODESELECT, TUIDC_RESOLUTION) here
    """

    HDR = 0
    SPEED = 1
    SENSITIVITY = 2


class TucsenModelProperties(pydantic.BaseModel):
    binning_to_resolution: Dict[Tuple[int, int], Tuple[int, int]]
    binning_to_set_value: Dict[Tuple[int, int], int]
    mode_to_line_rate_us: Dict[Union[Mode400BSIV3, ModeFL26BW, ModeAries, ModeLibra], float]
    pixel_size_um: float
    has_temperature_control: bool
    is_genicam: bool


class TucsenCamera(AbstractCamera):
    @staticmethod
    def _get_sn_by_model(camera_model: TucsenCameraModel) -> str:
        TUCAMINIT = TUCAM_INIT(0, "./".encode("utf-8"))
        TUCAM_Api_Init(pointer(TUCAMINIT))

        for i in range(TUCAMINIT.uiCamCount):
            TUCAMOPEN = TUCAM_OPEN(i, 0)
            TUCAM_Dev_Open(pointer(TUCAMOPEN))
            TUCAMVALUEINFO = TUCAM_VALUE_INFO(TUCAM_IDINFO.TUIDI_CAMERA_MODEL.value, 0, 0, 0)
            TUCAM_Dev_GetInfo(TUCAMOPEN.hIdxTUCam, pointer(TUCAMVALUEINFO))
            if TUCAMVALUEINFO.pText == camera_model.value:
                sn = TucsenCamera._read_camera_sn(TUCAMOPEN.hIdxTUCam)
                TUCAM_Dev_Close(TUCAMOPEN.hIdxTUCam)
                TUCAM_Api_Uninit()
                return sn

            TUCAM_Dev_Close(TUCAMOPEN.hIdxTUCam)

        TUCAM_Api_Uninit()
        return None

    @staticmethod
    def _read_camera_sn(camera_handle: c_void_p) -> str:
        cSN = (c_char * 64)()
        pSN = cast(cSN, c_char_p)
        TUCAMREGRW = TUCAM_REG_RW(1, pSN, 64)
        TUSDKdll.TUCAM_Reg_Read(camera_handle, TUCAMREGRW)
        sn = string_at(pSN).decode("utf-8")
        return sn

    @staticmethod
    def _open(index: Optional[int] = None, sn: Optional[str] = None) -> c_void_p:
        log = squid.logging.get_logger("TucsenCamera._open")

        if index is None and sn is None:
            raise ValueError("You must specify one of either index or sn.")
        elif index is not None and sn is not None:
            raise ValueError("You must specify only 1 of index or sn")

        TUCAMINIT = TUCAM_INIT(0, "./control".encode("utf-8"))
        TUCAM_Api_Init(pointer(TUCAMINIT))
        log.info(f"Connect {TUCAMINIT.uiCamCount} camera(s)")

        if index >= TUCAMINIT.uiCamCount:
            raise CameraError("Camera index out of range. Is the camera connected?")

        if sn is not None:
            for i in range(TUCAMINIT.uiCamCount):
                # We have to open each camera to read the serial number
                TUCAMOPEN = TUCAM_OPEN(i, 0)
                TUCAM_Dev_Open(pointer(TUCAMOPEN))

                if TucsenCamera._read_camera_sn(TUCAMOPEN.hIdxTUCam) == sn:
                    index = i
                    break
                else:
                    TUCAM_Dev_Close(TUCAMOPEN.hIdxTUCam)
            TUCAM_Api_Uninit()
            raise CameraError(f"Camera with serial number {sn} not found")
        else:
            TUCAMOPEN = TUCAM_OPEN(index, 0)
            TUCAM_Dev_Open(pointer(TUCAMOPEN))

        if TUCAMOPEN.hIdxTUCam == 0:
            raise CameraError("Open Tucsen camera failure!")
        else:
            log.info("Open Tucsen camera success!")

        return TUCAMOPEN.hIdxTUCam

    def __init__(
        self,
        camera_config: CameraConfig,
        hw_trigger_fn: Optional[Callable[[Optional[float]], bool]],
        hw_set_strobe_delay_ms_fn: Optional[Callable[[float], bool]],
    ):
        super().__init__(camera_config, hw_trigger_fn, hw_set_strobe_delay_ms_fn)

        # TODO: Open camera by model (We don't need it for Tucsen camera right now)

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
        self._is_streaming = threading.Event()

        # Keep the CFUNCTYPE alive on the instance: the SDK only borrows the pointer,
        # so if Python GC'd it a later callback would jump into freed memory.
        self._frame_callback_fn = BUFFER_CALLBACK(self._on_frame_callback)

        self._camera = TucsenCamera._open(index=0)
        self._model_properties = self._get_model_properties(self._config.camera_model)

        self._binning = self._config.default_binning
        if self._config.camera_model == TucsenCameraModel.FL26_BW:
            self._camera_mode = ModeFL26BW.STANDARD if self._config.default_binning == (1, 1) else ModeFL26BW.SENBIN
            # Low noise mode is not supported for FL26BW model yet.
        elif self._config.camera_model == TucsenCameraModel.DHYANA_400BSI_V3:
            self._camera_mode = Mode400BSIV3.HDR  # HDR as default
        elif (
            self._config.camera_model == TucsenCameraModel.LIBRA_25
            or self._config.camera_model == TucsenCameraModel.LIBRA_22
        ):
            self._camera_mode = ModeLibra.SENSITIVE  # SENSITIVE as default
        elif (
            self._config.camera_model == TucsenCameraModel.ARIES_6506
            or self._config.camera_model == TucsenCameraModel.ARIES_6510
        ):
            self._camera_mode = ModeAries.HDR  # HDR as default

        self._m_frame = None  # image buffer
        # We need to keep trigger attribute for starting and stopping streaming
        self._trigger_attr = TUCAM_TRIGGER_ATTR()
        self._capture_mode_genicam = TUCAM_CAPTURE_MODES.TUCCM_SEQUENCE.value

        # None until the camera is configured, so configuring (which sets the binning) doesn't push an exposure.
        self._exposure_time_ms: Optional[float] = None
        self._configure_camera()

        # We store exposure time so we don't need to worry about backing out strobe time from the
        # time stored on the camera.
        #
        # We just set it to some sane value to start.
        self._exposure_time_ms = 20

        self.temperature_reading_callback = None
        self._terminate_temperature_event = threading.Event()
        self.temperature_reading_thread = threading.Thread(target=self._check_temperature, daemon=True)
        self.temperature_reading_thread.start()

    @staticmethod
    def _get_model_properties(camera_model: TucsenCameraModel) -> TucsenModelProperties:
        if camera_model == TucsenCameraModel.DHYANA_400BSI_V3:
            binning_to_resolution = {
                (1, 1): (2048, 2048),
                # 1: (2048, 2048),  # Code 1 is enhance mode, which will modify pixel values. We don't use it.
                (2, 2): (1024, 1024),
                (4, 4): (512, 512),
            }
            binning_to_set_value = {
                (1, 1): 0,
                (2, 2): 2,
                (4, 4): 3,
            }
            mode_to_line_rate_us = {
                Mode400BSIV3.HDR: 11.2,
                Mode400BSIV3.CMS: 11.2,
                Mode400BSIV3.HIGH_SPEED: 7.2,
            }
            pixel_size_um = 6.5
            has_temperature_control = True
            is_genicam = False
        elif camera_model == TucsenCameraModel.FL26_BW:
            # TODO: Support binning for FL26BW model
            binning_to_resolution = {
                (1, 1): (6240, 4168),
                (2, 2): (3120, 2084),
            }
            binning_to_set_value = {
                (1, 1): 0,
                (2, 2): 1,
            }
            mode_to_line_rate_us = {
                ModeFL26BW.STANDARD: 34.67,
                ModeFL26BW.LOW_NOISE: 69.3,
                ModeFL26BW.SENBIN: 12.58,
            }
            pixel_size_um = 3.76
            has_temperature_control = True
            is_genicam = False
        elif camera_model == TucsenCameraModel.ARIES_6506 or camera_model == TucsenCameraModel.ARIES_6510:
            binning_to_set_value = {
                (1, 1): 0,
                (2, 2): 1,
                (4, 4): 2,
            }
            # Aries 6510 datasheet: 83 / 150 / 88 fps over 3200 rows. Only a fallback: the strobe delay uses the
            # camera's own row time (RollingSpeed), which follows its readout mode.
            mode_to_line_rate_us = {
                ModeAries.HDR: 3.75,
                ModeAries.SPEED: 2.08,
                ModeAries.SENSITIVITY: 3.55,
            }
            pixel_size_um = 6.5
            has_temperature_control = False
            is_genicam = True
            if camera_model == TucsenCameraModel.ARIES_6506:
                binning_to_resolution = {
                    (1, 1): (2400, 2400),
                    (2, 2): (1200, 1200),
                    (4, 4): (600, 600),
                }
            elif camera_model == TucsenCameraModel.ARIES_6510:
                binning_to_resolution = {
                    (1, 1): (3200, 3200),
                    (2, 2): (1600, 1600),
                    (4, 4): (800, 800),
                }
        elif camera_model == TucsenCameraModel.LIBRA_25 or camera_model == TucsenCameraModel.LIBRA_22:
            # TODO: Support binning for LIBRA_25 and LIBRA_22 model
            binning_to_resolution = {
                (1, 1): (5200, 4096),
                (2, 2): (2600, 2048),  # 2x2 binning should be the default
            }
            binning_to_set_value = {
                (1, 1): ModeLibra.RESOLUTION,
                (2, 2): ModeLibra.SENSITIVE,
            }
            mode_to_line_rate_us = {
                ModeLibra.RESOLUTION: 34.67,
                ModeLibra.SENSITIVE: 6.31,
            }
            pixel_size_um = 3.76
            has_temperature_control = True
            is_genicam = False
        else:
            raise ValueError(f"Unsupported camera model: {camera_model}")

        model_properties = TucsenModelProperties(
            binning_to_resolution=binning_to_resolution,
            binning_to_set_value=binning_to_set_value,
            mode_to_line_rate_us=mode_to_line_rate_us,
            pixel_size_um=pixel_size_um,
            has_temperature_control=has_temperature_control,
            is_genicam=is_genicam,
        )
        return model_properties

    def _configure_camera(self):
        # TODO: Add support for FL26BW model
        # TODO: For 400BSI V3, we use the default HDR mode for now.
        if self._model_properties.has_temperature_control:
            self.set_temperature(self._config.default_temperature)
        self.set_binning(*self._config.default_binning)
        # TODO: Set default roi
        if self._model_properties.is_genicam:
            self._log_link_mode()

    def _log_link_mode(self):
        # The Aries streams over one or two 10GigE links, chosen when it powers up. On one link full frames top out
        # around 50 fps instead of 83 (HDR).
        try:
            mode = self._get_genicam_parameter("GigEMode")["value"]
        except CameraError:
            return
        if mode == "SingleGigE":
            self._log.warning(
                "Camera is streaming over a single 10GigE link (GigEMode = SingleGigE), which limits full frames to "
                "about 50 fps. Power-cycle the camera with both cables connected to use both links."
            )
        else:
            self._log.info(f"Camera link: GigEMode = {mode}")

    def start_streaming(self):
        if self._is_streaming.is_set():
            self._log.debug("Already streaming, start_streaming is noop")
            return

        if self._m_frame is None:
            self._allocate_buffer()

        # Re-register each cycle (as the vendor examples do): it's undocumented whether
        # a registration survives Cap_Stop/Cap_Start or the Buf_Release/Alloc on rebinning.
        if TUCAM_Buf_DataCallBack(self._camera, self._frame_callback_fn, None) != TUCAMRET.TUCAMRET_SUCCESS:
            TUCAM_Buf_Release(self._camera)
            self._m_frame = None  # so a retry re-allocates the buffer
            raise CameraError("Failed to register frame callback")

        trigger_mode = self._capture_mode_genicam if self._model_properties.is_genicam else self._trigger_attr.nTgrMode
        if TUCAM_Cap_Start(self._camera, trigger_mode) != TUCAMRET.TUCAMRET_SUCCESS:
            TUCAM_Buf_Release(self._camera)
            self._m_frame = None  # so a retry re-allocates the buffer
            raise CameraError("Failed to start streaming")

        self._trigger_sent.clear()
        self._is_streaming.set()
        self._log.info("TUCam Camera starts streaming")

    def _allocate_buffer(self):
        self._m_frame = TUCAM_FRAME()
        self._m_frame.pBuffer = 0
        self._m_frame.ucFormatGet = TUFRM_FORMATS.TUFRM_FMT_USUAl.value
        self._m_frame.uiRsdSize = 1

        if TUCAM_Buf_Alloc(self._camera, pointer(self._m_frame)) != TUCAMRET.TUCAMRET_SUCCESS:
            raise CameraError("Failed to allocate buffer")

    def stop_streaming(self):
        if not self._is_streaming.is_set():
            self._log.debug("Already stopped, stop_streaming is noop")
            return

        # Clear _is_streaming first so the callback no-ops even if Cap_Stop fails and
        # close() still proceeds to Dev_Close (avoids a callback reading the dying handle).
        self._is_streaming.clear()
        self._trigger_sent.clear()
        # Every settings change that restarts the stream, a change of acquisition mode included, comes through here.
        self._unread_software_trigger_time = None

        # Vendor stop order: AbortWait then Cap_Stop (AbortWait is a harmless no-op now).
        if TUCAM_Buf_AbortWait(self._camera) != TUCAMRET.TUCAMRET_SUCCESS:
            self._log.error("Failed to abort wait for frame")
        if TUCAM_Cap_Stop(self._camera) != TUCAMRET.TUCAMRET_SUCCESS:
            raise CameraError("Failed to stop streaming")

        self._log.info("TUCam Camera streaming stopped")

    def get_is_streaming(self):
        return self._is_streaming.is_set()

    def close(self):
        # Under the trigger lock: a trigger still in send_trigger() on another thread (e.g. a confocal
        # scan being aborted, the camera re-armed and the scan retried) finishes before the SDK is torn down,
        # rather than calling into a closed handle. That hold is bounded (see control/rcm_scan_trigger.py).
        with self._trigger_lock:
            # Quiesce delivery before teardown so no callback fires into a closed handle.
            # Best-effort: a stop failure must not abort teardown, or the handle/SDK leaks.
            try:
                self.stop_streaming()
            except CameraError as e:
                self._log.error(f"stop_streaming failed during close, continuing teardown: {e}")
            if self.temperature_reading_thread is not None:
                self._terminate_temperature_event.set()
                self.temperature_reading_thread.join()
            if TUCAM_Dev_Close(self._camera) != TUCAMRET.TUCAMRET_SUCCESS:
                raise CameraError("Failed to close camera")
            TUCAM_Api_Uninit()
            self._log.info("Close Tucsen camera success")

    def _on_frame_callback(self):
        # Runs on TUCam's thread. The callback gets no frame pointer, so we re-fetch
        # the just-arrived frame from the handle via TUCAM_Buf_GetData.
        if not self._is_streaming.is_set():
            return  # cheap early-out for a late callback after stop
        # When the frame came in: before the wait for _frame_lock and before the frame is processed (see the late
        # reader in read_camera_frame).
        received_time = time.perf_counter()
        try:
            with self._frame_lock:  # serialized vs Buf_Release/Alloc in _update_internal_settings
                if not self._is_streaming.is_set():
                    return
                header = TUCAM_RAWIMG_HEADER()
                if TUCAM_Buf_GetData(self._camera, pointer(header)) != TUCAMRET.TUCAMRET_SUCCESS:
                    self._log.error("TUCAM_Buf_GetData failed in frame callback")
                    return
                if not header.pImgData or header.uiImgSize == 0:
                    self._log.error("Invalid frame header (null pImgData / zero size) in callback")
                    return
                # A single copy out of device memory: _process_raw_frame's rotate/flip returns a new array, so
                # it reads straight from the driver's buffer rather than from a copy of it.
                driver_view = self._header_to_numpy_view(header)
                frame = self._process_raw_frame(driver_view)
                if np.may_share_memory(frame, driver_view):
                    frame = frame.copy()
                camera_frame = CameraFrame(
                    frame_id=self._current_frame.frame_id + 1 if self._current_frame else 1,
                    timestamp=time.time(),
                    frame=frame,
                    frame_format=self.get_frame_format(),
                    frame_pixel_format=self.get_pixel_format(),
                )
                self._current_frame = camera_frame
                self._current_frame_received = (camera_frame.frame_id, received_time)
            # safe outside the lock: camera_frame is a private copy, device memory untouched
            self._propogate_frame(camera_frame)
            self._trigger_sent.clear()
        except Exception as e:
            self._log.exception(f"Exception in Tucsen frame callback: {e}")

    @staticmethod
    def _convert_header_to_numpy(header: TUCAM_RAWIMG_HEADER) -> np.ndarray:
        """A copy of the frame that stays valid after the driver reuses its buffer."""
        return TucsenCamera._header_to_numpy_view(header).copy()

    @staticmethod
    def _header_to_numpy_view(header: TUCAM_RAWIMG_HEADER) -> np.ndarray:
        """A view of the frame in device memory: only valid until the driver reuses the buffer, i.e. while
        _frame_lock is held in the frame callback."""
        # TODO: In the latest version of 400BSI V3, the readout data will match the
        # actual bit depth. We can't tell firmware version from SN yet, so we keep a
        # 16-bit buffer for old demo units. (Carried over from _convert_frame_to_numpy.)
        #
        # A flat reshape of the w*h*2 buffer is only correct with no row/column
        # padding, so reject padded frames rather than interleaving padding into pixels.
        if header.usXPadding or header.usYPadding:
            raise CameraError(
                f"Padded frames are not supported (usXPadding={header.usXPadding}, "
                f"usYPadding={header.usYPadding}); a flat reshape would corrupt pixels."
            )
        expected = header.usWidth * header.usHeight * 2  # MONO16: 2 bytes/pixel
        if header.uiImgSize < expected:
            raise CameraError(
                f"Frame size {header.uiImgSize} < expected {expected} " f"({header.usWidth}x{header.usHeight} MONO16)"
            )
        pixels = (c_uint16 * (header.usWidth * header.usHeight)).from_address(header.pImgData)
        return np.frombuffer(pixels, dtype=np.uint16).reshape((header.usHeight, header.usWidth))

    def read_camera_frame(self) -> Optional[CameraFrame]:
        # When this read began, on the clock of the trigger and frame times. How late the read is, for the late reader
        # below, is counted to here and not to the moment of the comparison: the steps in between can take a while.
        read_entry_time = time.perf_counter()
        if not self.get_is_streaming():
            self._log.error("Cannot read camera frame when not streaming.")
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
                self._log.warning(
                    f"Timed out after waiting {timeout_s=}[s] for frame ({starting_id=}), total_frame_time={self.get_total_frame_time()}."
                )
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

    def set_exposure_time(self, exposure_time_ms: float):
        if self.get_acquisition_mode() == CameraAcquisitionMode.HARDWARE_TRIGGER:
            strobe_time_ms = self.get_strobe_time()
            adjusted_exposure_time = exposure_time_ms + strobe_time_ms
            if self._hw_set_strobe_delay_ms_fn:
                self._log.debug(f"Setting hw strobe time to {strobe_time_ms} [ms]")
                self._hw_set_strobe_delay_ms_fn(strobe_time_ms)
        else:
            adjusted_exposure_time = exposure_time_ms

        if self._model_properties.is_genicam:
            self._set_genicam_parameter(
                "ExposureTime", int(adjusted_exposure_time * 1000), TUELEM_TYPE.TU_ElemInteger.value
            )
        else:
            if (
                TUCAM_Prop_SetValue(
                    self._camera, TUCAM_IDPROP.TUIDP_EXPOSURETM.value, c_double(adjusted_exposure_time), 0
                )
                != TUCAMRET.TUCAMRET_SUCCESS
            ):
                raise CameraError("Failed to set exposure time")

        self._exposure_time_ms = exposure_time_ms
        self._trigger_sent.clear()

    def get_exposure_time(self) -> float:
        return self._exposure_time_ms

    def get_exposure_limits(self) -> Tuple[float, float]:
        if self._model_properties.is_genicam:
            param_info = self._get_genicam_parameter("ExposureTime")
            return param_info["min"] / 1000.0, param_info["max"] / 1000.0  # read in us, convert to ms
        else:
            prop = TUCAM_PROP_ATTR()
            prop.idProp = TUCAM_IDPROP.TUIDP_EXPOSURETM.value
            prop.nIdxChn = 0
            if TUCAM_Prop_GetAttr(self._camera, pointer(prop)) != TUCAMRET.TUCAMRET_SUCCESS:
                raise CameraError("Failed to get exposure time limits")
            self._log.info(f"Exposure limits: {prop.dbValMin}, {prop.dbValMax}")
            return prop.dbValMin, prop.dbValMax

    def _calculate_strobe_delay(self):
        # Line rate: FL 26BW: 34.67 us for standard resolution; 69.3 us for low noise; 12.58 us for SenBin
        #            400BSI V3: 7.2 us for high speed; 11.2 us for other gain modes
        #            Aries: read from the camera (RollingSpeed)
        # Right now we are only using 400BSI V3's HDR mode.
        # TODO: Support more modes.
        _, _, _, height = self.get_region_of_interest()
        line_time_us = self._model_properties.mode_to_line_rate_us[self._camera_mode]
        if self._model_properties.is_genicam:
            try:
                rolling_speed_us = float(self._get_genicam_parameter("RollingSpeed")["value"])
            except CameraError as e:
                self._log.warning(f"Could not read the camera's row time (RollingSpeed), using {line_time_us} us: {e}")
            else:
                if rolling_speed_us > 0:
                    line_time_us = rolling_speed_us
        readout_time_ms = line_time_us * height * self._binning[1] / 1000.0

        if self._model_properties.is_genicam:
            param_info = self._get_genicam_parameter("TriggerInputDelay")
            trigger_delay_ms = param_info["value"] / 1000.0  # read in us, convert to ms
        else:
            trigger_attr = TUCAM_TRIGGER_ATTR()
            if TUCAM_Cap_GetTrigger(self._camera, pointer(trigger_attr)) != TUCAMRET.TUCAMRET_SUCCESS:
                raise CameraError("Failed to get trigger delay")
            trigger_delay_ms = trigger_attr.nDelayTm

        self._strobe_delay_ms = readout_time_ms + trigger_delay_ms

    def get_strobe_time(self) -> float:
        return self._strobe_delay_ms

    def set_frame_format(self, frame_format: CameraFrameFormat):
        if frame_format != CameraFrameFormat.RAW:
            raise ValueError("Only the RAW frame format is supported by this camera.")

    def get_frame_format(self) -> CameraFrameFormat:
        return CameraFrameFormat.RAW

    def set_pixel_format(self, pixel_format: CameraPixelFormat):
        # TODO: This is temporary before we move to support the new version of 400BSI V3 hardware and FL26BW model.
        if pixel_format != CameraPixelFormat.MONO16:
            raise ValueError(f"Pixel format {pixel_format} is not supported by this camera.")

    def get_pixel_format(self) -> CameraPixelFormat:
        # TODO: This is temporary before we move to support the new version of 400BSI V3 hardware and FL26BW model.
        return CameraPixelFormat.MONO16

    def get_available_pixel_formats(self) -> Sequence[CameraPixelFormat]:
        return [CameraPixelFormat.MONO16]

    def _update_internal_settings(self):
        # Hold _frame_lock across the free+realloc so an in-flight callback (which holds
        # the same lock to read pImgData) can't read a freed buffer. _calculate_strobe_delay
        # stays outside: on genicam it issues SDK queries that would lengthen the held region.
        with self._frame_lock:
            if TUCAM_Buf_Release(self._camera) != TUCAMRET.TUCAMRET_SUCCESS:
                raise CameraError("Failed to release buffer")
            self._allocate_buffer()
        self._calculate_strobe_delay()

    def _raw_set_resolution(self, bin_value: int):
        with self._pause_streaming():
            if (
                TUCAM_Capa_SetValue(self._camera, TUCAM_IDCAPA.TUIDC_RESOLUTION.value, c_int(bin_value))
                != TUCAMRET.TUCAMRET_SUCCESS
            ):
                raise CameraError("Cannot set camera binning.")
            if self._config.camera_model == TucsenCameraModel.FL26_BW:
                self._camera_mode = ModeFL26BW.STANDARD if bin_value == 0 else ModeFL26BW.SENBIN
            self._update_internal_settings()

    def _raw_set_binning_genicam(self, binning_value: int):
        with self._pause_streaming():
            self._set_genicam_parameter("BinningSelector", binning_value, TUELEM_TYPE.TU_ElemEnumeration.value)
            self._update_internal_settings()

    def set_binning(self, binning_factor_x: int, binning_factor_y: int):
        # TODO: Add support for FL26BW model
        if not (binning_factor_x, binning_factor_y) in self._model_properties.binning_to_set_value:
            raise CameraError(f"No binning option exists for {binning_factor_x}x{binning_factor_y}")
        # The raw setters recompute the readout (strobe) time from self._binning, so it must hold the new binning
        # first; otherwise the readout time was the previous binning's (e.g. 48 ms instead of 12 ms going from
        # 4x4 back to 1x1 on an Aries).
        # One pause (and trigger lock) around the binning and the exposure re-apply: streaming must not resume, and
        # no trigger fire, with the new binning but the previous exposure and MCU strobe delay. The raw setters'
        # own pause nests inside this one.
        with self._pause_streaming():
            previous_binning = self._binning
            self._binning = (binning_factor_x, binning_factor_y)
            try:
                if self._model_properties.is_genicam:
                    self._raw_set_binning_genicam(
                        self._model_properties.binning_to_set_value[(binning_factor_x, binning_factor_y)]
                    )
                else:
                    self._raw_set_resolution(
                        self._model_properties.binning_to_set_value[(binning_factor_x, binning_factor_y)]
                    )
            except Exception:
                self._binning = previous_binning
                raise
            # In hardware trigger mode the camera exposure and the MCU strobe delay are derived from the readout time.
            if self._exposure_time_ms is not None:
                self.set_exposure_time(self._exposure_time_ms)

    def get_binning(self) -> Tuple[int, int]:
        return self._binning

    def get_binning_options(self) -> Sequence[Tuple[int, int]]:
        # TODO: Add support for FL26BW model
        return self._model_properties.binning_to_set_value.keys()

    def get_resolution(self) -> Tuple[int, int]:
        # TODO: Add support for FL26BW model
        if self._model_properties.is_genicam:
            return self._model_properties.binning_to_resolution[self._binning]
        else:
            idx = c_int(0)
            if (
                TUCAM_Capa_GetValue(self._camera, TUCAM_IDCAPA.TUIDC_RESOLUTION.value, pointer(idx))
                != TUCAMRET.TUCAMRET_SUCCESS
            ):
                raise CameraError("Failed to get resolution")
            return self._model_properties.binning_to_resolution[self._binning]

    def get_pixel_size_unbinned_um(self) -> float:
        return self._model_properties.pixel_size_um

    def get_pixel_size_binned_um(self) -> float:
        return self.get_pixel_size_unbinned_um() * self.get_binning()[0]

    def set_analog_gain(self, analog_gain: float):
        if self._config.camera_model == TucsenCameraModel.FL26_BW:
            self._raw_set_analog_gain_fl26bw(analog_gain)
        else:
            raise NotImplementedError("Analog gain is not implemented for this camera.")

    def get_analog_gain(self) -> float:
        if self._config.camera_model == TucsenCameraModel.FL26_BW:
            return self._raw_get_analog_gain_fl26bw()
        else:
            raise NotImplementedError("Analog gain is not implemented for this camera.")

    def get_gain_range(self) -> CameraGainRange:
        if self._config.camera_model == TucsenCameraModel.FL26_BW:
            # These values are not accurate gain values. They are for selecting gain mode for FL26BW model.
            return CameraGainRange(min_gain=0, max_gain=3, gain_step=1)
        else:
            raise NotImplementedError("Analog gain is not implemented for this camera.")

    def get_white_balance_gains(self) -> Tuple[float, float, float]:
        raise NotImplementedError("White Balance Gains not implemented for the Tucsen driver.")

    def set_white_balance_gains(self, red_gain: float, green_gain: float, blue_gain: float):
        raise NotImplementedError("White Balance Gains not implemented for the Tucsen driver.")

    def set_auto_white_balance_gains(self) -> Tuple[float, float, float]:
        raise NotImplementedError("White Balance Gains not implemented for the Tucsen driver.")

    def set_black_level(self, black_level: float):
        raise NotImplementedError("Black levels are not implemented for the Tucsen driver.")

    def get_black_level(self) -> float:
        raise NotImplementedError("Black levels are not implemented for the Tucsen driver.")

    def set_region_of_interest(self, offset_x: int, offset_y: int, width: int, height: int):
        # TODO: limit range of values to be within the camera's capabilities
        if self._model_properties.is_genicam:
            nHOffset = control.utils.truncate_to_interval(offset_x, 8)
            nVOffset = control.utils.truncate_to_interval(offset_y, 2)
            nWidth = control.utils.truncate_to_interval(width, 8)
            nHeight = control.utils.truncate_to_interval(height, 2)
        else:
            roi_attr = TUCAM_ROI_ATTR()
            roi_attr.bEnable = 1
            # These values must be a multiple of 4. When using 11bit mode, they must be a multiple of 32 (not supported yet).
            roi_attr.nHOffset = control.utils.truncate_to_interval(offset_x, 4)
            roi_attr.nVOffset = control.utils.truncate_to_interval(offset_y, 4)
            roi_attr.nWidth = control.utils.truncate_to_interval(width, 4)
            roi_attr.nHeight = control.utils.truncate_to_interval(height, 4)

        with self._pause_streaming():
            if self._model_properties.is_genicam:
                # The region is Width/Height/OffsetX/OffsetY. The MultiROI* nodes are read-only while MultiROIMode
                # is off, and writes to them were silently ignored. Offsets go to 0 first so the new size always
                # fits the sensor, then the size, then the offsets.
                integer = TUELEM_TYPE.TU_ElemInteger.value
                self._set_genicam_parameter("OffsetX", 0, integer)
                self._set_genicam_parameter("OffsetY", 0, integer)
                self._set_genicam_parameter("Width", nWidth, integer)
                self._set_genicam_parameter("Height", nHeight, integer)
                self._set_genicam_parameter("OffsetX", nHOffset, integer)
                self._set_genicam_parameter("OffsetY", nVOffset, integer)
            else:
                if TUCAM_Cap_SetROI(self._camera, roi_attr) != TUCAMRET.TUCAMRET_SUCCESS:
                    raise CameraError(
                        f"Failed to set ROI: {roi_attr.nHOffset}, {roi_attr.nVOffset}, {roi_attr.nWidth}, {roi_attr.nHeight}"
                    )
            self._update_internal_settings()
            # The readout (strobe) time follows the region height; in hardware trigger mode the camera exposure and
            # the MCU strobe delay are derived from it, so re-apply them as a trigger-mode change does.
            self.set_exposure_time(self._exposure_time_ms)

    def get_region_of_interest(self) -> Tuple[int, int, int, int]:
        if self._model_properties.is_genicam:
            h_offset = self._get_genicam_parameter("OffsetX")["value"]
            v_offset = self._get_genicam_parameter("OffsetY")["value"]
            width = self._get_genicam_parameter("Width")["value"]
            height = self._get_genicam_parameter("Height")["value"]
            return (h_offset, v_offset, width, height)
        else:
            roi_attr = TUCAM_ROI_ATTR()
            if TUCAM_Cap_GetROI(self._camera, pointer(roi_attr)) != TUCAMRET.TUCAMRET_SUCCESS:
                raise CameraError("Failed to get ROI")
            return (roi_attr.nHOffset, roi_attr.nVOffset, roi_attr.nWidth, roi_attr.nHeight)

    def _set_acquisition_mode_imp(self, acquisition_mode: CameraAcquisitionMode):
        self._log.debug(f"Setting acquisition mode to {acquisition_mode}")
        with self._pause_streaming():
            if (
                not self._model_properties.is_genicam
                and TUCAM_Cap_GetTrigger(self._camera, pointer(self._trigger_attr)) != TUCAMRET.TUCAMRET_SUCCESS
            ):
                raise CameraError("Failed to get trigger attributes")
            if acquisition_mode == CameraAcquisitionMode.SOFTWARE_TRIGGER:
                if self._model_properties.is_genicam:
                    self._set_genicam_parameter("TriggerMode", 2, TUELEM_TYPE.TU_ElemEnumeration.value)
                else:
                    self._trigger_attr.nTgrMode = TUCAM_CAPTURE_MODES.TUCCM_TRIGGER_SOFTWARE.value
            elif acquisition_mode == CameraAcquisitionMode.CONTINUOUS:
                if self._model_properties.is_genicam:
                    self._set_genicam_parameter("TriggerMode", 0, TUELEM_TYPE.TU_ElemEnumeration.value)
                else:
                    self._trigger_attr.nTgrMode = TUCAM_CAPTURE_MODES.TUCCM_SEQUENCE.value
            elif acquisition_mode == CameraAcquisitionMode.HARDWARE_TRIGGER:
                if self._model_properties.is_genicam:
                    self._set_genicam_parameter("TriggerMode", 1, TUELEM_TYPE.TU_ElemEnumeration.value)
                    self._set_genicam_parameter("TriggerExposureType", 1, TUELEM_TYPE.TU_ElemEnumeration.value)
                else:
                    self._trigger_attr.nTgrMode = TUCAM_CAPTURE_MODES.TUCCM_TRIGGER_STANDARD.value
            else:
                raise ValueError(f"Unhandled {acquisition_mode=}")
            if not self._model_properties.is_genicam:
                self._trigger_attr.nBufFrames = 1
                if TUCAM_Cap_SetTrigger(self._camera, self._trigger_attr) != TUCAMRET.TUCAMRET_SUCCESS:
                    raise CameraError("Failed to set acquisition mode")
            self._update_internal_settings()
            self.set_exposure_time(self._exposure_time_ms)

    def get_acquisition_mode(self) -> CameraAcquisitionMode:
        if self._model_properties.is_genicam:
            if self._get_genicam_parameter("TriggerMode")["value"] == "Software":
                return CameraAcquisitionMode.SOFTWARE_TRIGGER
            elif self._get_genicam_parameter("TriggerMode")["value"] == "FreeRunning":
                return CameraAcquisitionMode.CONTINUOUS
            elif self._get_genicam_parameter("TriggerMode")["value"] == "Standard":
                return CameraAcquisitionMode.HARDWARE_TRIGGER
            else:
                raise ValueError(f"Unknown tucsen trigger source mode {trigger_value}")
        else:
            trigger_attr = TUCAM_TRIGGER_ATTR()
            if TUCAM_Cap_GetTrigger(self._camera, pointer(trigger_attr)) != TUCAMRET.TUCAMRET_SUCCESS:
                raise CameraError("Failed to get acquisition mode")
            if trigger_attr.nTgrMode == TUCAM_CAPTURE_MODES.TUCCM_TRIGGER_SOFTWARE.value:
                return CameraAcquisitionMode.SOFTWARE_TRIGGER
            elif trigger_attr.nTgrMode == TUCAM_CAPTURE_MODES.TUCCM_SEQUENCE.value:
                return CameraAcquisitionMode.CONTINUOUS
            elif trigger_attr.nTgrMode == TUCAM_CAPTURE_MODES.TUCCM_TRIGGER_STANDARD.value:
                return CameraAcquisitionMode.HARDWARE_TRIGGER
            else:
                raise ValueError(f"Unknown tucsen trigger source mode {trigger_attr.nTgrMode=}")

    def set_temperature_reading_callback(self, func: Callable):
        self.temperature_reading_callback = func

    def set_temperature(self, temperature: float):
        t = temperature * 10 + 500
        if (
            TUCAM_Prop_SetValue(self._camera, TUCAM_IDPROP.TUIDP_TEMPERATURE.value, c_double(t), 0)
            != TUCAMRET.TUCAMRET_SUCCESS
        ):
            self._log.exception(f"Failed to set temperature to {temperature}C")
            raise

    def get_temperature(self) -> float:
        if self._model_properties.is_genicam:
            return self._get_genicam_parameter("DeviceTemperature")["value"]
        else:
            t = c_double(0)
            if (
                TUCAM_Prop_GetValue(self._camera, TUCAM_IDPROP.TUIDP_TEMPERATURE.value, pointer(t), 0)
                != TUCAMRET.TUCAMRET_SUCCESS
            ):
                self._log.exception("Failed to get temperature")
                raise
            return t.value

    def _check_temperature(self):
        while not self._terminate_temperature_event.is_set():
            time.sleep(2)
            try:
                temperature = self.get_temperature()
                if self.temperature_reading_callback is not None:
                    try:
                        self.temperature_reading_callback(temperature)
                    except Exception as ex:
                        self._log.exception(f"Temperature read callback failed: {ex}")
                        pass
            except Exception as e:
                self._log.exception(f"Failed to read temperature in callback: {e}")
                pass

    def _send_trigger_imp(self, illumination_time: Optional[float] = None):
        if self.get_acquisition_mode() == CameraAcquisitionMode.HARDWARE_TRIGGER and not self._hw_trigger_fn:
            raise CameraError("In HARDWARE_TRIGGER mode, but no hw trigger function given.")

        if not self.get_is_streaming():
            raise CameraError(f"Camera is not streaming, cannot send trigger.")

        if not self.get_ready_for_trigger():
            raise CameraError(
                f"Requested trigger too early (last trigger was {time.time() - self._last_trigger_timestamp} [s] ago), refusing."
            )
        if self.get_acquisition_mode() == CameraAcquisitionMode.HARDWARE_TRIGGER:
            self._hw_trigger_fn(illumination_time)
        elif self.get_acquisition_mode() == CameraAcquisitionMode.SOFTWARE_TRIGGER:
            # Before the camera gets the trigger: the frame callback runs on the SDK's thread, and the frame of this
            # trigger must come in at a later time than this one (see the late reader in read_camera_frame).
            self._unread_software_trigger_time = time.perf_counter()
            if self._model_properties.is_genicam:
                self._set_genicam_parameter("TriggerSoftwarePulse", 1, TUELEM_TYPE.TU_ElemCommand.value)
            else:
                TUCAM_Cap_DoSoftwareTrigger(self._camera)
            self._last_trigger_timestamp = time.time()
            self._trigger_sent.set()

    def _get_ready_for_trigger_imp(self) -> bool:
        if time.time() - self._last_trigger_timestamp > 1.5 * ((self.get_total_frame_time() + 4) / 1000.0):
            self._trigger_sent.clear()
        return not self._trigger_sent.is_set()

    def set_auto_exposure(self, enable=False):
        value = 1 if enable else 0
        if self._model_properties.is_genicam:
            self._set_genicam_parameter("ExposureAuto", value, TUELEM_TYPE.TU_ElemEnumeration.value)
        else:
            if (
                TUCAM_Capa_SetValue(self._camera, TUCAM_IDCAPA.TUIDC_ATEXPOSURE.value, value)
                != TUCAMRET.TUCAMRET_SUCCESS
            ):
                raise CameraError("Failed to set auto exposure")

        if enable:
            self.log.info("Auto exposure enabled")
        else:
            self.log.info("Auto exposure disabled")

    def _raw_set_analog_gain_fl26bw(self, gain: float):
        # For FL26BW model
        # Gain0: System Gain (DN/e-): 1.28; Full Well Capacity (e-): 49000; Readout Noise (e-): 2.7(Median), 3.3(RMS)
        # Gain1: System Gain (DN/e-): 3.98; Full Well Capacity (e-): 15700; Readout Noise (e-): 1.0(Median), 1.3(RMS)
        # Gain2: System Gain (DN/e-): 8.0; Full Well Capacity (e-): 7800; Readout Noise (e-): 0.95(Median), 1.2(RMS)
        # Gain3: System Gain (DN/e-): 20; Full Well Capacity (e-): 3000; Readout Noise (e-): 0.85(Median), 1.0(RMS)
        if (
            TUCAM_Prop_SetValue(self._camera, TUCAM_IDPROP.TUIDP_GLOBALGAIN.value, c_double(gain), 0)
            != TUCAMRET.TUCAMRET_SUCCESS
        ):
            raise CameraError("Failed to set analog gain")

    def _raw_get_analog_gain_fl26bw(self) -> float:
        # For FL26BW model
        gain_value = c_double(0)
        if (
            TUCAM_Prop_GetValue(self._camera, TUCAM_IDPROP.TUIDP_GLOBALGAIN.value, pointer(gain_value), 0)
            != TUCAMRET.TUCAMRET_SUCCESS
        ):
            raise CameraError("Failed to get analog gain")

        return gain_value.value

    def _get_genicam_parameter(self, param_name: str) -> Dict[str, any]:
        """
        Get a GenICam parameter value and its attributes.

        Args:
            param_name: Name of the parameter (e.g., "ExposureTime", "AnalogGain")

        Returns:
            Dictionary containing parameter info including type, value, min, max, access rights, etc.

        Raises:
            CameraError: If the camera doesn't support GenICam or if parameter retrieval fails
        """
        if not self._model_properties.is_genicam:
            raise CameraError("This camera model does not support GenICam interface")

        # Element type names for logging
        elem_type_names = [
            "Value",
            "Base",
            "Integer",
            "Boolean",
            "Command",
            "Float",
            "String",
            "Register",
            "Category",
            "Enumeration",
            "EnumEntry",
            "Port",
        ]

        # Access mode names
        access_names = ["NI", "NA", "WO", "RO", "RW"]

        # Create element structure
        node = TUCAM_ELEMENT()
        node.pName = param_name.encode("utf-8")

        # Get element attributes
        result = TUCAM_GenICam_ElementAttr(self._camera, pointer(node), node.pName, TUXML_DEVICE.TU_CAMERA_XML.value)
        if result != TUCAMRET.TUCAMRET_SUCCESS:
            raise CameraError(f"Failed to get GenICam parameter attributes for '{param_name}'")

        # Prepare return dictionary
        param_info = {
            "name": param_name,
            "type": elem_type_names[node.Type] if node.Type < len(elem_type_names) else "Unknown",
            "type_value": node.Type,
            "access": access_names[node.Access] if node.Access < len(access_names) else "Unknown",
            "level": node.Level,
        }

        # Get value based on type
        elemtype = TUELEM_TYPE

        try:
            # Boolean type
            if node.Type == elemtype.TU_ElemBoolean.value:
                param_info["value"] = bool(node.uValue.Int64.nVal)
                param_info["min"] = 0
                param_info["max"] = 1

            # Integer or Command type
            elif node.Type in [elemtype.TU_ElemInteger.value, elemtype.TU_ElemCommand.value]:
                param_info["value"] = node.uValue.Int64.nVal
                param_info["min"] = node.uValue.Int64.nMin
                param_info["max"] = node.uValue.Int64.nMax

            # Float type
            elif node.Type == elemtype.TU_ElemFloat.value:
                param_info["value"] = node.uValue.Double.dbVal
                param_info["min"] = node.uValue.Double.dbMin
                param_info["max"] = node.uValue.Double.dbMax

            # String or Register type
            elif node.Type in [elemtype.TU_ElemString.value, elemtype.TU_ElemRegister.value]:
                # Allocate buffer for string value
                buf = create_string_buffer(node.uValue.Int64.nMax + 1)
                memset(buf, 0, node.uValue.Int64.nMax + 1)
                node.pTransfer = cast(buf, c_char_p)

                # Get the string value
                result = TUCAM_GenICam_GetElementValue(self._camera, pointer(node), TUXML_DEVICE.TU_CAMERA_XML.value)
                if result != TUCAMRET.TUCAMRET_SUCCESS:
                    raise CameraError(f"Failed to get string value for parameter '{param_name}'")

                param_info["value"] = node.pTransfer.decode("utf-8") if node.pTransfer else ""
                param_info["max_length"] = node.uValue.Int64.nMax

            # Enumeration type
            elif node.Type == elemtype.TU_ElemEnumeration.value:
                param_info["value_index"] = node.uValue.Int64.nVal
                param_info["min"] = node.uValue.Int64.nMin
                param_info["max"] = node.uValue.Int64.nMax

                # Get enum entries
                if node.pEntries:
                    strlist = ctypes.cast(node.pEntries, ctypes.POINTER(ctypes.c_char_p))
                    entries = []
                    num_entries = node.uValue.Int64.nMax - node.uValue.Int64.nMin + 1
                    for i in range(num_entries):
                        if strlist[i]:
                            entries.append(strlist[i].decode("utf-8"))
                    param_info["enum_entries"] = entries
                    param_info["value"] = (
                        entries[node.uValue.Int64.nVal] if 0 <= node.uValue.Int64.nVal < len(entries) else None
                    )

            else:
                param_info["value"] = None
                self._log.warning(f"Unsupported GenICam parameter type: {node.Type}")

        except Exception as e:
            self._log.exception(f"Error getting GenICam parameter '{param_name}': {e}")
            raise CameraError(f"Failed to get GenICam parameter '{param_name}': {str(e)}")

        return param_info

    def _set_genicam_parameter(self, param_name: str, value: any, param_type: int) -> bool:
        """
        Set a GenICam parameter value.

        Args:
            param_name: Name of the parameter (e.g., "ExposureTime", "AnalogGain")
            value: Value to set (type depends on parameter)
            param_type: Parameter type from TUELEM_TYPE (e.g., TU_ElemFloat)

        Returns:
            True if successful

        Raises:
            CameraError: If the camera doesn't support GenICam or if parameter setting fails

        Example:
            from control.TUCam import TUELEM_TYPE

            camera.set_genicam_parameter("ExposureTime", 5.0, TUELEM_TYPE.TU_ElemFloat.value)
            camera.set_genicam_parameter("BlackLevel", 100, TUELEM_TYPE.TU_ElemInteger.value)
            camera.set_genicam_parameter("ReverseX", True, TUELEM_TYPE.TU_ElemBoolean.value)
            camera.set_genicam_parameter("AnalogGain", 1, TUELEM_TYPE.TU_ElemEnumeration.value)
        """
        if not self._model_properties.is_genicam:
            raise CameraError("This camera model does not support GenICam interface")

        # Element type names for logging
        elem_type_names = [
            "Value",
            "Base",
            "Integer",
            "Boolean",
            "Command",
            "Float",
            "String",
            "Register",
            "Category",
            "Enumeration",
            "EnumEntry",
            "Port",
        ]

        # Create element structure
        node = TUCAM_ELEMENT()
        node.pName = param_name.encode("utf-8")
        node.Type = param_type

        elemtype = TUELEM_TYPE

        try:
            # Boolean type
            if node.Type == elemtype.TU_ElemBoolean.value:
                node.uValue.Int64.nVal = 1 if value else 0
                result = TUCAM_GenICam_SetElementValue(self._camera, pointer(node), TUXML_DEVICE.TU_CAMERA_XML.value)
                if result != TUCAMRET.TUCAMRET_SUCCESS:
                    raise CameraError(f"Failed to set boolean parameter '{param_name}'")
                self._log.info(f"[{elem_type_names[node.Type]}] Set {param_name} = {bool(node.uValue.Int64.nVal)}")

            # Command type
            elif node.Type == elemtype.TU_ElemCommand.value:
                node.uValue.Int64.nVal = int(value)
                result = TUCAM_GenICam_SetElementValue(self._camera, pointer(node), TUXML_DEVICE.TU_CAMERA_XML.value)
                if result != TUCAMRET.TUCAMRET_SUCCESS:
                    raise CameraError(f"Failed to execute command '{param_name}'")
                self._log.info(f"[{elem_type_names[node.Type]}] Executed command {param_name}")

            # Integer type
            elif node.Type == elemtype.TU_ElemInteger.value:
                node.uValue.Int64.nVal = int(value)

                result = TUCAM_GenICam_SetElementValue(self._camera, pointer(node), TUXML_DEVICE.TU_CAMERA_XML.value)
                if result != TUCAMRET.TUCAMRET_SUCCESS:
                    raise CameraError(f"Failed to set integer parameter '{param_name}'")
                self._log.info(f"[{elem_type_names[node.Type]}] Set {param_name} = {node.uValue.Int64.nVal}")

            # Float type
            elif node.Type == elemtype.TU_ElemFloat.value:
                node.uValue.Double.dbVal = float(value)

                result = TUCAM_GenICam_SetElementValue(self._camera, pointer(node), TUXML_DEVICE.TU_CAMERA_XML.value)
                if result != TUCAMRET.TUCAMRET_SUCCESS:
                    raise CameraError(f"Failed to set float parameter '{param_name}'")
                self._log.info(f"[{elem_type_names[node.Type]}] Set {param_name} = {node.uValue.Double.dbVal}")

            # String or Register type
            elif node.Type in [elemtype.TU_ElemString.value, elemtype.TU_ElemRegister.value]:
                # Convert value to bytes and set
                node.pTransfer = str(value).encode("utf-8")
                result = TUCAM_GenICam_SetElementValue(self._camera, pointer(node), TUXML_DEVICE.TU_CAMERA_XML.value)
                if result != TUCAMRET.TUCAMRET_SUCCESS:
                    raise CameraError(f"Failed to set string parameter '{param_name}'")
                self._log.info(f"[{elem_type_names[node.Type]}] Set {param_name} = {value}")

            # Enumeration type
            elif node.Type == elemtype.TU_ElemEnumeration.value:
                # For enums without querying, we can only set by index
                if not isinstance(value, int):
                    raise ValueError(
                        f"When setting enum parameter '{param_name}' without querying, value must be an integer index"
                    )

                node.uValue.Int64.nVal = int(value)

                result = TUCAM_GenICam_SetElementValue(self._camera, pointer(node), TUXML_DEVICE.TU_CAMERA_XML.value)
                if result != TUCAMRET.TUCAMRET_SUCCESS:
                    raise CameraError(f"Failed to set enum parameter '{param_name}'")
                self._log.info(f"[{elem_type_names[node.Type]}] Set {param_name} = index {value}")

            else:
                raise ValueError(f"Unsupported GenICam parameter type: {node.Type}")

        except Exception as e:
            if isinstance(e, CameraError):
                raise
            self._log.exception(f"Error setting GenICam parameter '{param_name}': {e}")
            raise CameraError(f"Failed to set GenICam parameter '{param_name}': {str(e)}")

        return True
