import argparse
import cv2
import time
import numpy as np
import PySpin
from typing import Callable, Dict, Optional, Sequence, Tuple, Union
import threading

from control._def import *
from squid.abc import (
    AbstractCamera,
    CameraError,
    CameraFrame,
    CameraFrameFormat,
    CameraGainRange,
    CameraAcquisitionMode,
)
from squid.config import CameraConfig, CameraPixelFormat, FLIRCameraModel, CameraSensor
import control._def as _def

# The nodes a LEVEL hardware trigger sets (HARDWARE_TRIGGER_MODE = LEVEL), in write order: the selector before the
# nodes it selects (TriggerMode and TriggerSource are written between it and the rest), a level activation before
# TriggerWidth (which needs one; the controller's pulse width is the exposure), and TriggerOverlap Off so a trigger
# that arrives during readout is disregarded rather than taken as a corrupted frame. Each node is remembered before
# it is first written and put back, in reverse order, when hardware trigger mode is left, so a camera is never left
# in a mode this driver did not find it in.
LEVEL_TRIGGER_NODES = (
    ("TriggerSelector", "FrameStart"),
    ("TriggerActivation", "LevelHigh"),
    ("ExposureMode", "TriggerWidth"),
    ("TriggerOverlap", "Off"),
)

# Trigger-to-exposure latency under SensorShutterMode = GlobalReset, in microseconds: with every row starting to
# expose at the trigger, this is the whole strobe delay pushed to the controller (the rolling model's rows x line
# time collapses to it). 0 until bench check B2 measures it on the BFS-U3-63S4; a value that is too small fires the
# illumination before the sensor exposes, so the measurement replaces it, never a guess.
GLOBAL_RESET_TRIGGER_LATENCY_US = 0

# The trigger-ready output (CAMERA_TRIGGER_READY_OUTPUT): Line2 (pin 3) is the only non-isolated line of the
# Blackfly S that can be an output (Line1 is the slow opto-isolated one), so the trigger input has to be another
# line (FLIR_TRIGGER_INPUT_LINE). FrameTriggerWait is HIGH while the camera can take the next trigger; the controller's
# ready input is pulled up, so an unplugged cable reads HIGH, and HIGH therefore has to mean NOT ready: the line is
# inverted, LOW = ready. Bench check B3 confirms the value at the controller pin.
READY_OUTPUT_LINE = "Line2"
READY_OUTPUT_LINE_INVERTER = True

# Sensor readout time in ms per (AdcBitDepth, PixelFormat) as the camera reports them, used only under a confirmed
# global reset: there the strobe term of the frame time is ~0, so live view would re-trigger while the sensor still
# reads out, and with TriggerOverlap Off the camera silently drops those triggers. Seeded with 1/fps from FLIR's
# BFS-U3-63S4 frame-rate table at 3072 x 2048 (14-bit: 30 fps in every format; 10-bit: format dependent), provisional
# until bench check B4 measures the trigger-ready gap. "*" = every format at that depth.
GLOBAL_RESET_READOUT_MS: Dict[Tuple[str, str], float] = {
    ("Bit10", "Mono8"): 16.9,
    ("Bit10", "Mono10p"): 25.0,
    ("Bit10", "Mono12p"): 33.3,
    ("Bit10", "Mono10"): 50.0,
    ("Bit10", "Mono12"): 50.0,
    ("Bit10", "Mono16"): 50.0,
    ("Bit14", "*"): 33.3,
}


def global_reset_readout_ms(adc_bit_depth: str, pixel_format: str) -> float:
    """The readout time for a (AdcBitDepth, PixelFormat) pair the camera reports, or raise: an unknown pair would
    otherwise get a readiness window that lets live view trigger into the readout."""
    for key in ((adc_bit_depth, pixel_format), (adc_bit_depth, "*")):
        if key in GLOBAL_RESET_READOUT_MS:
            return GLOBAL_RESET_READOUT_MS[key]
    raise CameraError(
        f"No readout time known for AdcBitDepth={adc_bit_depth}, PixelFormat={pixel_format} under global reset; "
        "add it to GLOBAL_RESET_READOUT_MS"
    )


class ReadType:
    """
    Use the following constants to determine whether nodes are read
    as Value nodes or their individual types.
    """

    VALUE = (0,)
    INDIVIDUAL = 1


try:
    if CHOSEN_READ == "VALUE":
        CHOSEN_READ = ReadType.VALUE
    else:
        CHOSEN_READ = ReadType.INDIVIDUAL
except:
    CHOSEN_READ = ReadType.INDIVIDUAL


def get_value_node(node):
    """
    Retrieves and prints the display name and value of all node types as value nodes.
    A value node is a general node type that allows for the reading and writing of any node type as a string.

    :param node: Node to get information from.
    :type node: INode
    :param level: Depth to indent output.
    :return: node name and value, both strings
    :rtype: (str (node name),str (node value)
    """
    try:
        # Create value node
        node_value = PySpin.CValuePtr(node)

        # Retrieve display name
        #
        # *** NOTES ***
        # A node's 'display name' is generally more appropriate for output and
        # user interaction whereas its 'name' is what the camera understands.
        # Generally, its name is the same as its display name but without
        # spaces - for instance, the name of the node that houses a camera's
        # serial number is 'DeviceSerialNumber' while its display name is
        # 'Device Serial Number'.
        name = node_value.GetName()

        # Retrieve value of any node type as string
        #
        # *** NOTES ***
        # Because value nodes return any node type as a string, it can be much
        # easier to deal with nodes as value nodes rather than their actual
        # individual types.
        value = node_value.ToString()
        return (name, value)
    except PySpin.SpinnakerException as ex:
        print("Error: %s" % ex)
        return ("", None)


def get_string_node(node):
    """
    Retrieves the display name and value of a string node.

    :param node: Node to get information from.
    :type node: INode
    :return: Tuple of node name and value
    :rtype: (str,str)
    """
    try:
        # Create string node
        node_string = PySpin.CStringPtr(node)

        # Retrieve string node value
        #
        # *** NOTES ***
        # Functions in Spinnaker C++ that use gcstring types
        # are substituted with Python strings in PySpin.
        # The only exception is shown in the DeviceEvents example, where
        # the callback function still uses a wrapped gcstring type.
        name = node_string.GetName()

        # Ensure that the value length is not excessive for printing
        value = node_string.GetValue()

        # Print value; 'level' determines the indentation level of output
        return (name, value)

    except PySpin.SpinnakerException as ex:
        print("Error: %s" % ex)
        return ("", None)


def get_integer_node(node):
    """
    Retrieves and prints the display name and value of an integer node.

    :param node: Node to get information from.
    :type node: INode
    :return: Tuple of node name and value
    :rtype: (str, int)
    """
    try:
        # Create integer node
        node_integer = PySpin.CIntegerPtr(node)

        # Get display name
        name = node_integer.GetName()

        # Retrieve integer node value
        #
        # *** NOTES ***
        # All node types except base nodes have a ToString()
        # method which returns a value as a string.
        value = node_integer.GetValue()

        # Print value
        return (name, value)

    except PySpin.SpinnakerException as ex:
        print("Error: %s" % ex)
        return ("", None)


def get_float_node(node):
    """
    Retrieves the name and value of a float node.

    :param node: Node to get information from.
    :type node: INode
    :return: Tuple of node name and value
    :rtype: (str, float)
    """
    try:

        # Create float node
        node_float = PySpin.CFloatPtr(node)

        # Get display name
        name = node_float.GetName()

        # Retrieve float value
        value = node_float.GetValue()

        # Print value
        return (name, value)

    except PySpin.SpinnakerException as ex:
        print("Error: %s" % ex)
        return ("", None)


def get_boolean_node(node):
    """
    Retrieves the display name and value of a Boolean node.

    :param node: Node to get information from.
    :type node: INode
    :return: Tuple of node name and value
    :rtype: (str, bool)
    """
    try:
        # Create Boolean node
        node_boolean = PySpin.CBooleanPtr(node)

        # Get display name
        name = node_boolean.GetName()

        # Retrieve Boolean value
        value = node_boolean.GetValue()

        # Print Boolean value
        # NOTE: In Python a Boolean will be printed as "True" or "False".
        return (name, value)

    except PySpin.SpinnakerException as ex:
        print("Error: %s" % ex)
        return ("", None)


def get_command_node(node):
    """
    This function retrieves the name and tooltip of a command
    The tooltip is printed below because command nodes do not have an intelligible
    value.

    :param node: Node to get information from.
    :type node: INode
    :return: node name and tooltip as a tuple
    :rtype: (str, str)
    """
    try:
        result = True

        # Create command node
        node_command = PySpin.CCommandPtr(node)

        # Get display name
        name = node_command.GetName()

        # Retrieve tooltip
        #
        # *** NOTES ***
        # All node types have a tooltip available. Tooltips provide useful
        # information about nodes. Command nodes do not have a method to
        # retrieve values as their is no intelligible value to retrieve.
        tooltip = node_command.GetToolTip()

        # Ensure that the value length is not excessive for printing

        # Print display name and tooltip
        return (name, tooltip)

    except PySpin.SpinnakerException as ex:
        print("Error: %s" % ex)
        return ("", None)


def get_enumeration_node_and_current_entry(node):
    """
    This function retrieves and prints the display names of an enumeration node
    and its current entry (which is actually housed in another node unto itself).

    :param node: Node to get information from.
    :type node: INode
    :return: name and symbolic of current entry in enumeration
    :rtype: (str,str)
    """
    try:
        # Create enumeration node
        node_enumeration = PySpin.CEnumerationPtr(node)

        # Retrieve current entry as enumeration node
        #
        # *** NOTES ***
        # Enumeration nodes have three methods to differentiate between: first,
        # GetIntValue() returns the integer value of the current entry node;
        # second, GetCurrentEntry() returns the entry node itself; and third,
        # ToString() returns the symbolic of the current entry.
        node_enum_entry = PySpin.CEnumEntryPtr(node_enumeration.GetCurrentEntry())

        # Get display name
        name = node_enumeration.GetName()

        # Retrieve current symbolic
        #
        # *** NOTES ***
        # Rather than retrieving the current entry node and then retrieving its
        # symbolic, this could have been taken care of in one step by using the
        # enumeration node's ToString() method.
        entry_symbolic = node_enum_entry.GetSymbolic()

        # Print current entry symbolic
        return (name, entry_symbolic)

    except PySpin.SpinnakerException as ex:
        print("Error: %s" % ex)
        return ("", None)


def get_category_node_and_all_features(node):
    """
    This function retrieves and prints out the display name of a category node
    before printing all child nodes. Child nodes that are also category nodes
    are also retrieved recursively

    :param node: Category node to get information from.
    :type node: INode
    :return: Dictionary of category node features
    :rtype: dict
    """
    return_dict = {}
    try:
        # Create category node
        node_category = PySpin.CCategoryPtr(node)

        # Get and print display name
        # Retrieve and iterate through all children
        #
        # *** NOTES ***
        # The two nodes that typically have children are category nodes and
        # enumeration nodes. Throughout the examples, the children of category nodes
        # are referred to as features while the children of enumeration nodes are
        # referred to as entries. Keep in mind that enumeration nodes can be cast as
        # category nodes, but category nodes cannot be cast as enumerations.
        for node_feature in node_category.GetFeatures():

            # Ensure node is readable
            if not PySpin.IsReadable(node_feature):
                continue

            # Category nodes must be dealt with separately in order to retrieve subnodes recursively.
            if node_feature.GetPrincipalInterfaceType() == PySpin.intfICategory:
                return_dict[PySpin.CCategoryPtr(node_feature).GetName()] = get_category_node_and_all_features(
                    node_feature
                )

            # Cast all non-category nodes as value nodes
            #
            # *** NOTES ***
            # If dealing with a variety of node types and their values, it may be
            # simpler to cast them as value nodes rather than as their individual types.
            # However, with this increased ease-of-use, functionality is sacrificed.
            elif CHOSEN_READ == ReadType.VALUE:
                node_name, node_value = get_value_node(node_feature)
                return_dict[node_name] = node_value

            # Cast all non-category nodes as actual types
            elif CHOSEN_READ == ReadType.INDIVIDUAL:
                node_name = ""
                node_value = None
                if node_feature.GetPrincipalInterfaceType() == PySpin.intfIString:
                    node_name, node_value = get_string_node(node_feature)
                elif node_feature.GetPrincipalInterfaceType() == PySpin.intfIInteger:
                    node_name, node_value = get_integer_node(node_feature)
                elif node_feature.GetPrincipalInterfaceType() == PySpin.intfIFloat:
                    node_name, node_value = get_float_node(node_feature)
                elif node_feature.GetPrincipalInterfaceType() == PySpin.intfIBoolean:
                    node_name, node_value = get_boolean_node(node_feature)
                elif node_feature.GetPrincipalInterfaceType() == PySpin.intfICommand:
                    node_name, node_value = get_command_node(node_feature)
                elif node_feature.GetPrincipalInterfaceType() == PySpin.intfIEnumeration:
                    node_name, node_value = get_enumeration_node_and_current_entry(node_feature)
                return_dict[node_name] = node_value

    except PySpin.SpinnakerException as ex:
        print("Error: %s" % ex)

    return return_dict


def get_device_info(cam):
    nodemap_tldevice = cam.GetTLDeviceNodeMap()
    device_info_dict = {}
    device_info_dict["TLDevice"] = get_category_node_and_all_features(nodemap_tldevice.GetNode("Root"))
    return device_info_dict


def get_device_info_full(cam, get_genicam=False):
    device_info_dict = {}
    nodemap_gentl = cam.GetTLDeviceNodeMap()
    device_info_dict["TLDevice"] = get_category_node_and_all_features(nodemap_gentl.GetNode("Root"))

    nodemap_tlstream = cam.GetTLStreamNodeMap()
    device_info_dict["TLStream"] = get_category_node_and_all_features(nodemap_tlstream.GetNode("Root"))
    if get_genicam:
        cam.Init()

        nodemap_applayer = cam.GetNodeMap()
        device_info_dict["GenICam"] = get_category_node_and_all_features(nodemap_applayer.GetNode("Root"))

        cam.DeInit()
    return device_info_dict


def retrieve_all_camera_info(get_genicam=False):
    system = PySpin.System.GetInstance()
    cam_list = system.GetCameras()
    device_num = cam_list.GetSize()
    return_list = []
    if device_num > 0:
        for i, cam in enumerate(cam_list):
            return_list.append(get_device_info_full(cam, get_genicam=get_genicam))
        try:
            del cam
        except NameError:
            pass
    cam_list.Clear()
    system.ReleaseInstance()
    return return_list


def get_sn_by_model(model_name):
    system = PySpin.System.GetInstance()
    cam_list = system.GetCameras()
    device_num = cam_list.GetSize()
    sn_to_return = None
    if device_num > 0:
        for i, cam in enumerate(cam_list):
            device_info = get_device_info(cam)
            try:
                if device_info["TLDevice"]["DeviceInformation"]["DeviceModelName"] == model_name:
                    sn_to_return = device_info["TLDevice"]["DeviceInformation"]["DeviceSerialNumber"]
                    break
            except KeyError:
                pass
        try:
            del cam
        except NameError:
            pass
    cam_list.Clear()
    system.ReleaseInstance()
    return sn_to_return


class ImageEventHandler(PySpin.ImageEventHandler):
    def __init__(self, parent):
        super(ImageEventHandler, self).__init__()

        self.camera = parent  # Camera() type object

        self._processor = PySpin.ImageProcessor()
        self._processor.SetColorProcessing(PySpin.SPINNAKER_COLOR_PROCESSING_ALGORITHM_HQ_LINEAR)

    def OnImageEvent(self, raw_image):
        if raw_image.IsIncomplete():
            print("Image incomplete with image status %i ..." % raw_image.GetImageStatus())
            return
        elif self.camera.is_color and "mono" not in self.camera.pixel_format.lower():
            if (
                "10" in self.camera.pixel_format
                or "12" in self.camera.pixel_format
                or "14" in self.camera.pixel_format
                or "16" in self.camera.pixel_format
            ):
                rgb_image = self._processor.Convert(raw_image, PySpin.PixelFormat_RGB16)
            else:
                rgb_image = self._processor.Convert(raw_image, PySpin.PixelFormat_RGB8)
            numpy_image = rgb_image.GetNDArray()
        else:
            if self.camera.convert_pixel_format:
                converted_image = self._processor.Convert(raw_image, self.camera.conversion_pixel_format)
                numpy_image = converted_image.GetNDArray()
                if self.camera.conversion_pixel_format == PySpin.PixelFormat_Mono12:
                    numpy_image = numpy_image << 4
            else:
                try:
                    numpy_image = raw_image.GetNDArray()
                except PySpin.SpinnakerException:
                    converted_image = self.one_frame_post_processor.Convert(raw_image, PySpin.PixelFormat_Mono8)
                    numpy_image = converted_image.GetNDArray()
                if self.camera.pixel_format == "MONO12":
                    numpy_image = numpy_image << 4

        # Process frame and create CameraFrame object
        processed_frame = self.camera._process_raw_frame(numpy_image)

        with self.camera._frame_lock:
            self.camera.frame_ID_software = self.camera.frame_ID_software + 1
            self.camera.frame_ID = raw_image.GetFrameID()
            if self.camera.trigger_mode == TriggerMode.HARDWARE:
                if self.camera.frame_ID_offset_hardware_trigger == None:
                    self.camera.frame_ID_offset_hardware_trigger = self.camera.frame_ID
                self.camera.frame_ID = self.camera.frame_ID - self.camera.frame_ID_offset_hardware_trigger
            self.camera.timestamp = time.time()

            camera_frame = CameraFrame(
                frame_id=self.camera.frame_ID,
                timestamp=self.camera.timestamp,
                frame=processed_frame,
                frame_format=self.camera.get_frame_format(),
                frame_pixel_format=self.camera.get_pixel_format(),
            )
            self.camera.current_frame = camera_frame

        # Propagate to callbacks
        self.camera._propogate_frame(camera_frame)


class FLIRCamera(AbstractCamera):

    def __init__(
        self,
        camera_config: CameraConfig,
        hw_trigger_fn: Optional[Callable[[Optional[float]], bool]],
        hw_set_strobe_delay_ms_fn: Optional[Callable[[float], bool]],
    ):
        super().__init__(camera_config, hw_trigger_fn, hw_set_strobe_delay_ms_fn)

        # Map camera models to sensors
        model_to_sensor = {
            FLIRCameraModel.BFS_U3_63S4M_C: CameraSensor.IMX178,
        }

        # Set pixel size based on camera model/sensor
        if camera_config.camera_model and camera_config.camera_model in model_to_sensor:
            sensor = model_to_sensor[camera_config.camera_model]
            self.PIXEL_SIZE_UM = _def.CAMERA_PIXEL_SIZE_UM[sensor.value]
        else:
            self.PIXEL_SIZE_UM = _def.CAMERA_PIXEL_SIZE_UM[CameraSensor.IMX178.value]

        self._frame_lock = threading.Lock()
        self._last_trigger_timestamp = 0
        self._trigger_sent = threading.Event()
        self._trigger_sent.clear()

        self.py_spin_system = PySpin.System.GetInstance()
        self.camera_list = self.py_spin_system.GetCameras()
        self.sn = camera_config.serial_number

        # Camera-specific attributes
        self.is_global_shutter = False  # Can be made configurable
        self.device_info_dict = None
        self.device_index = 0
        self.camera = None  # PySpin CameraPtr type
        self.gamma_lut = None
        self.contrast_lut = None
        self.color_correction_param = None

        self.one_frame_post_processor = PySpin.ImageProcessor()
        self.conversion_pixel_format = PySpin.PixelFormat_Mono8
        self.convert_pixel_format = False
        self.one_frame_post_processor.SetColorProcessing(PySpin.SPINNAKER_COLOR_PROCESSING_ALGORITHM_HQ_LINEAR)

        self.auto_exposure_mode = None
        self.auto_gain_mode = None
        self.auto_wb_mode = None
        self.auto_wb_profile = None

        self.exposure_time = 1  # unit: ms
        self.analog_gain = 0
        self.frame_ID = -1
        self.frame_ID_software = -1
        self.frame_ID_offset_hardware_trigger = 0
        self.timestamp = 0

        self.image_locked = False
        self.current_frame = None

        self.callback_is_enabled = False
        self.is_streaming = False

        self.GAIN_MAX = 24
        self.GAIN_MIN = 0
        self.GAIN_STEP = 1
        self.EXPOSURE_TIME_MS_MIN = 0.01
        self.EXPOSURE_TIME_MS_MAX = 4000

        self.trigger_mode = None
        self.pixel_size_byte = 1
        # Node values as the camera had them before this driver's LEVEL / global-reset setup first wrote them,
        # written back on every switch out of hardware trigger mode and when such a setup fails part way.
        self._restore_on_leave: Dict[str, Union[str, bool]] = {}
        # True only while the camera has confirmed LEVEL trigger + global reset (the HARDWARE_TRIGGER_GLOBAL_RESET
        # opt-in): set by _apply_global_reset_mode after the read-back, cleared on every acquisition mode change.
        self._global_reset_verified: bool = False
        # Readout time added to the live-view readiness window while global reset is confirmed, else 0.
        self._global_reset_readout_ms: float = 0.0

        # below are values for IMX226 (MER2-1220-32U3M) - to make configurable
        self.row_period_us = 10
        self.row_numbers = 3036
        self.exposure_delay_us_8bit = 650
        self.exposure_delay_us = self.exposure_delay_us_8bit * self.pixel_size_byte
        self.strobe_delay_us = self.exposure_delay_us + self.row_period_us * self.pixel_size_byte * (
            self.row_numbers - 1
        )

        self.pixel_format = None  # use the default pixel format

        self.is_live = False  # this determines whether a new frame received will be handled in the streamHandler

        self.image_event_handler = ImageEventHandler(self)

        # Open the camera
        self._open_camera(camera_config)

    def _open_camera(self, camera_config: CameraConfig):
        """Internal method to open and initialize the camera."""
        try:
            if self.camera:
                self.camera.DeInit()
                del self.camera
        except AttributeError:
            pass

        self.camera_list.Clear()
        self.camera_list = self.py_spin_system.GetCameras()
        device_num = self.camera_list.GetSize()
        if device_num == 0:
            raise CameraError("Could not find any USB camera devices!")

        if self.sn is None:
            self.device_index = 0
            self.camera = self.camera_list.GetByIndex(0)
        else:
            self.camera = self.camera_list.GetBySerial(str(self.sn))

        self.device_info_dict = get_device_info_full(self.camera, get_genicam=True)

        self.camera.Init()
        self.nodemap = self.camera.GetNodeMap()
        try:
            self._check_opt_in_support()
        except CameraError:
            # Refused at open: nothing of this object may outlive the refusal (the teardown the driver's own
            # shutdown does), so the camera is free for the next open in this process.
            self.camera.DeInit()
            self.camera = None
            self.camera_list.Clear()
            self.py_spin_system.ReleaseInstance()
            raise

        # White balance applies to a colour camera only (is_color itself is AbstractCamera's property, derived from
        # the pixel format the camera is running; at this point the configured default is what it is about to run)
        if (
            CameraPixelFormat.is_color_format(camera_config.default_pixel_format)
            and camera_config.default_white_balance_gains
        ):
            wb = camera_config.default_white_balance_gains
            self.set_white_balance_gains(wb.r, wb.g, wb.b)

        # set to highest possible framerate
        PySpin.CBooleanPtr(self.nodemap.GetNode("AcquisitionFrameRateEnable")).SetValue(True)
        target_rate = 1000
        for decrement in range(0, 1000):
            try:
                PySpin.CFloatPtr(self.nodemap.GetNode("AcquisitionFrameRate")).SetValue(target_rate - decrement)
                break
            except PySpin.SpinnakerException as ex:
                pass

        # turn off device throughput limit
        node_throughput_limit = PySpin.CIntegerPtr(self.nodemap.GetNode("DeviceLinkThroughputLimit"))
        node_throughput_limit.SetValue(node_throughput_limit.GetMax())

        self.Width = PySpin.CIntegerPtr(self.nodemap.GetNode("Width")).GetValue()
        self.Height = PySpin.CIntegerPtr(self.nodemap.GetNode("Height")).GetValue()

        self.WidthMaxAbsolute = PySpin.CIntegerPtr(self.nodemap.GetNode("SensorWidth")).GetValue()
        self.HeightMaxAbsolute = PySpin.CIntegerPtr(self.nodemap.GetNode("SensorHeight")).GetValue()

        self.set_region_of_interest(0, 0, self.WidthMaxAbsolute, self.HeightMaxAbsolute)

        self.WidthMax = PySpin.CIntegerPtr(self.nodemap.GetNode("WidthMax")).GetValue()
        self.HeightMax = PySpin.CIntegerPtr(self.nodemap.GetNode("HeightMax")).GetValue()
        self.OffsetX = PySpin.CIntegerPtr(self.nodemap.GetNode("OffsetX")).GetValue()
        self.OffsetY = PySpin.CIntegerPtr(self.nodemap.GetNode("OffsetY")).GetValue()

        # disable gamma
        PySpin.CBooleanPtr(self.nodemap.GetNode("GammaEnable")).SetValue(False)

        # Apply default configuration
        if camera_config.default_pixel_format:
            self.set_pixel_format(camera_config.default_pixel_format)

        if camera_config.default_binning:
            self.set_binning(camera_config.default_binning[0], camera_config.default_binning[1])

        if camera_config.default_roi and any(r is not None for r in camera_config.default_roi):
            roi = camera_config.default_roi
            offset_x = roi[0] if roi[0] is not None else 0
            offset_y = roi[1] if roi[1] is not None else 0
            width = roi[2] if roi[2] is not None else self.WidthMax
            height = roi[3] if roi[3] is not None else self.HeightMax
            self.set_region_of_interest(offset_x, offset_y, width, height)

    # Callback management now handled by base class AbstractCamera
    # Users should use add_frame_callback() and remove_frame_callback() instead

    def close(self):
        self._restore_trigger_nodes_before_close()
        try:
            self.camera.DeInit()
            del self.camera
        except AttributeError:
            pass
        self.camera = None
        self.auto_gain_mode = None
        self.auto_exposure_mode = None
        self.auto_wb_mode = None
        self.auto_wb_profile = None
        self.device_info_dict = None
        self.gamma_lut = None
        self.contrast_lut = None
        self.color_correction_param = None
        self.last_raw_image = None
        self.last_converted_image = None
        self.last_numpy_image = None

    def set_exposure_time(self, exposure_time_ms: float):
        """Sets the exposure time in ms. Disables auto-exposure."""
        use_strobe = self.trigger_mode == TriggerMode.HARDWARE  # true if using hardware trigger
        self.nodemap = self.camera.GetNodeMap()

        if self._level_trigger_active():
            # ExposureMode = TriggerWidth: the controller's pulse is the exposure, so neither ExposureTime nor
            # ExposureAuto is touched (both are the camera's in that mode; ExposureAuto was turned off before
            # TriggerWidth was set). The value is what the pulse derives from.
            self.exposure_time = exposure_time_ms
        else:
            node_auto_exposure = PySpin.CEnumerationPtr(self.nodemap.GetNode("ExposureAuto"))
            node_auto_exposure_off = PySpin.CEnumEntryPtr(node_auto_exposure.GetEntryByName("Off"))
            if not PySpin.IsReadable(node_auto_exposure_off) or not PySpin.IsWritable(node_auto_exposure):
                raise CameraError("Unable to set exposure manually (cannot disable auto exposure)")

            if node_auto_exposure.GetIntValue() != node_auto_exposure_off.GetValue():
                self.auto_exposure_mode = PySpin.CEnumEntryPtr(node_auto_exposure.GetCurrentEntry()).GetValue()

            node_auto_exposure.SetIntValue(node_auto_exposure_off.GetValue())

            node_exposure_time = PySpin.CFloatPtr(self.nodemap.GetNode("ExposureTime"))
            if not PySpin.IsWritable(node_exposure_time):
                # ExposureMode = TriggerWidth makes ExposureTime read-only: an earlier session that exited or crashed
                # in LEVEL trigger mode leaves the camera there until it is power-cycled.
                raise CameraError(
                    "Unable to set exposure manually after disabling auto exposure "
                    f"(ExposureMode={self._read_enum('ExposureMode')}; TriggerWidth means an earlier LEVEL-trigger "
                    "session left the camera there: power-cycle the camera)"
                )

            if use_strobe == False or self.is_global_shutter:
                self.exposure_time = exposure_time_ms
                node_exposure_time.SetValue(exposure_time_ms * 1000.0)
            else:
                # set the camera exposure time such that the active exposure time (illumination on time) is the desired value
                self.exposure_time = exposure_time_ms
                # add an additional 500 us so that the illumination can fully turn off before rows start to end exposure
                camera_exposure_time = (
                    self.exposure_delay_us
                    + self.exposure_time * 1000
                    + self.row_period_us * self.pixel_size_byte * (self.row_numbers - 1)
                    + 500
                )  # add an additional 500 us so that the illumination can fully turn off before rows start to end exposure
                node_exposure_time.SetValue(camera_exposure_time)

        # Set hardware strobe delay if in hardware trigger mode
        if use_strobe and self._hw_set_strobe_delay_ms_fn:
            self._hw_set_strobe_delay_ms_fn(self.get_strobe_time())

    def get_exposure_time(self) -> float:
        """Returns the current exposure time in milliseconds."""
        return self.exposure_time

    def get_exposure_limits(self) -> Tuple[float, float]:
        """Return the valid range of exposure times in inclusive milliseconds."""
        return (self.EXPOSURE_TIME_MS_MIN, self.EXPOSURE_TIME_MS_MAX)

    def get_strobe_time(self) -> float:
        """
        Given the current exposure time, return the strobe time such that
        get_strobe_time() + get_exposure_time() == total frame time. In milliseconds.

        Under a confirmed global reset every row starts exposing at the trigger, so the strobe
        delay is the sensor's trigger latency alone; otherwise the rolling-shutter model.
        """
        if self._global_reset_active():
            return GLOBAL_RESET_TRIGGER_LATENCY_US / 1000.0
        return self.strobe_delay_us / 1000.0

    def _global_reset_active(self) -> bool:
        """True while the camera has confirmed LEVEL trigger + global reset.

        The driver's own record of the read-back, not the setting plus the trigger mode: after a setup the
        camera refused, those two would still say global reset. With the opt-in off it is never set.
        """
        return self._global_reset_verified

    def _apply_global_reset_mode(self) -> None:
        """Put the sensor in global reset (SensorShutterMode = GlobalReset), read it back, or raise.

        Called only from _configure_hardware_trigger, after the LEVEL node set, and a no-op unless the
        HARDWARE_TRIGGER_GLOBAL_RESET opt-in is on together with HARDWARE_TRIGGER_MODE = LEVEL (global reset is
        meaningless with a fixed-width EDGE trigger). SensorShutterMode is a Guru node other FLIR models may not
        expose or let a host write, so with the opt-in off it is never touched. The previous value is remembered
        and put back on leaving hardware trigger mode.
        """
        if not _def.use_level_trigger_global_reset():
            return
        try:
            self._remember("SensorShutterMode")
            self._set_enum("SensorShutterMode", "GlobalReset")
        except CameraError as ex:
            raise CameraError(
                f"This camera rejected SensorShutterMode = GlobalReset ({ex}). "
                "Turn off HARDWARE_TRIGGER_GLOBAL_RESET or use a camera that supports it."
            ) from ex
        read_back = self._read_enum("SensorShutterMode")
        if read_back != "GlobalReset":
            raise CameraError(
                f"This camera accepted the global reset write but reports SensorShutterMode={read_back} instead "
                "of GlobalReset. Refusing to acquire with rolling-shutter strobe timing."
            )
        self._global_reset_verified = True
        self._log.info("Camera is in LEVEL trigger + global reset mode.")

    def _entry_available(self, node_name: str, entry_name: str) -> bool:
        """Whether this camera model implements `entry_name` on enumeration node `node_name` (read only, nothing
        written). IsImplemented, not IsReadable: an entry can be unavailable in the camera's current state (a level
        activation while ExposureMode is Timed) and still be there once the switch sets that state."""
        node = PySpin.CEnumerationPtr(self.nodemap.GetNode(node_name))
        return bool(PySpin.IsImplemented(node) and PySpin.IsImplemented(node.GetEntryByName(entry_name)))

    def _check_opt_in_support(self) -> None:
        """Refuse to open a camera that cannot do what an enabled trigger setting needs, naming the setting.

        Called from _open_camera right after the nodemap is read, so a machine configured for a capability its
        camera lacks fails at startup rather than at its first hardware trigger switch. With every setting at its
        default it asks the camera nothing. The only write it makes (LineSelector, with the ready output on, because
        the LineMode / LineSource entries are those of the selected line) is put back before it returns.
        """
        needs = []  # (node, entry, needed by, remedy)
        if _def.FLIR_TRIGGER_INPUT_LINE != "Line2":
            needs.append(
                (
                    "TriggerSource",
                    _def.FLIR_TRIGGER_INPUT_LINE,
                    "FLIR_TRIGGER_INPUT_LINE",
                    "Set FLIR_TRIGGER_INPUT_LINE to a line this camera has.",
                )
            )
        if _def.HARDWARE_TRIGGER_MODE == HardwareTriggerMode.LEVEL:
            needs += [
                (node, entry, "HARDWARE_TRIGGER_MODE = LEVEL", "Set HARDWARE_TRIGGER_MODE = EDGE.")
                for node, entry in LEVEL_TRIGGER_NODES
            ]
        if _def.use_level_trigger_global_reset():
            needs.append(
                (
                    "SensorShutterMode",
                    "GlobalReset",
                    "HARDWARE_TRIGGER_GLOBAL_RESET",
                    "Turn off HARDWARE_TRIGGER_GLOBAL_RESET.",
                )
            )
        line_needs = []
        if _def.CAMERA_TRIGGER_READY_OUTPUT:
            if _def.FLIR_TRIGGER_INPUT_LINE == READY_OUTPUT_LINE:
                raise CameraError(
                    f"FLIR_TRIGGER_INPUT_LINE is {READY_OUTPUT_LINE}, the only line that can drive the trigger-ready "
                    "output: one pin cannot be both. Set FLIR_TRIGGER_INPUT_LINE = Line3 (pin 1) or turn off "
                    "CAMERA_TRIGGER_READY_OUTPUT."
                )
            ready = ("CAMERA_TRIGGER_READY_OUTPUT", "Turn off CAMERA_TRIGGER_READY_OUTPUT.")
            needs.append(("LineSelector", READY_OUTPUT_LINE) + ready)
            line_needs = [("LineMode", "Output") + ready, ("LineSource", "FrameTriggerWait") + ready]

        def require(node, entry, needed_by, remedy):
            if not self._entry_available(node, entry):
                raise CameraError(f"This camera does not support {node} = {entry}, which {needed_by} needs. {remedy}")

        for need in needs:
            require(*need)

        # Node state survives DeInit until the camera is power-cycled. A camera found already in TriggerWidth or
        # GlobalReset was left there by an earlier session that exited or crashed while hardware-triggered; the
        # values it had before are unknown, so this driver would restore it to nothing it can vouch for.
        found = []
        if _def.HARDWARE_TRIGGER_MODE == HardwareTriggerMode.LEVEL:
            found.append(("ExposureMode", "TriggerWidth"))
        if _def.use_level_trigger_global_reset():
            found.append(("SensorShutterMode", "GlobalReset"))
        for node, left_in in found:
            if self._read_enum(node) == left_in:
                raise CameraError(
                    f"This camera reports {node}={left_in} at open: an earlier session left it in LEVEL trigger mode "
                    "and its original values are unknown. Power-cycle the camera, then start again."
                )

        if line_needs:
            previous_line = self._read_enum("LineSelector")
            self._set_enum("LineSelector", READY_OUTPUT_LINE)
            try:
                for need in line_needs:
                    require(*need)
            finally:
                self._set_enum("LineSelector", previous_line)

    def _refresh_global_reset_readout(self) -> None:
        """Re-read the readout time the readiness window adds under a confirmed global reset (0 otherwise), keyed by
        the ADC depth and pixel format the camera reports, not the ones Squid asked for."""
        if self._global_reset_active():
            self._global_reset_readout_ms = global_reset_readout_ms(
                self._read_enum("AdcBitDepth"), self._read_enum("PixelFormat")
            )
        else:
            self._global_reset_readout_ms = 0.0

    def _apply_trigger_ready_output(self) -> None:
        """Drive Line2 as the trigger-ready signal (FrameTriggerWait), LOW = ready, read it back, or raise.

        Called only from _configure_hardware_trigger and a no-op unless the CAMERA_TRIGGER_READY_OUTPUT opt-in is
        on. The controller gates the next trigger on this line, so a line configured as something else would
        either stall the sequence or let it fire blind; neither may be discovered silently. The Line nodes are not
        remembered or restored: the output stays meaningful for the next run, and nothing in the switch undoes it.
        """
        if not _def.CAMERA_TRIGGER_READY_OUTPUT:
            return
        try:
            self._set_enum("LineSelector", READY_OUTPUT_LINE)
            self._set_bool("V3_3Enable", False)  # the pin is GPIO, not the 3.3 V rail
            self._set_enum("LineMode", "Output")
            self._set_enum("LineSource", "FrameTriggerWait")
            self._set_bool("LineInverter", READY_OUTPUT_LINE_INVERTER)
        except CameraError as ex:
            raise CameraError(
                f"This camera rejected the trigger-ready output setup on {READY_OUTPUT_LINE} ({ex}). "
                "Turn off CAMERA_TRIGGER_READY_OUTPUT or use a camera that supports it."
            ) from ex
        source = self._read_enum("LineSource")
        if source != "FrameTriggerWait":
            raise CameraError(
                f"This camera reports {READY_OUTPUT_LINE} LineSource={source} instead of FrameTriggerWait. "
                "Refusing to let a controller gate triggers on a line that is not trigger-ready."
            )
        inverter = bool(PySpin.CBooleanPtr(self.nodemap.GetNode("LineInverter")).GetValue())
        if inverter != READY_OUTPUT_LINE_INVERTER:
            raise CameraError(
                f"This camera reports the {READY_OUTPUT_LINE} LineInverter as {inverter} instead of "
                f"{READY_OUTPUT_LINE_INVERTER} (LOW = ready at the controller). An unplugged ready cable would read as ready."
            )
        self._log.info(
            f"Camera {READY_OUTPUT_LINE} is configured as the trigger-ready output (FrameTriggerWait), active low."
        )

    def update_camera_exposure_time(self):
        self.set_exposure_time(self.exposure_time)

    def set_analog_gain(self, analog_gain: float):
        """Set analog gain as an input multiple. Disables auto-gain."""
        self.nodemap = self.camera.GetNodeMap()

        node_auto_gain = PySpin.CEnumerationPtr(self.nodemap.GetNode("GainAuto"))
        node_auto_gain_off = PySpin.CEnumEntryPtr(node_auto_gain.GetEntryByName("Off"))
        if not PySpin.IsReadable(node_auto_gain_off) or not PySpin.IsWritable(node_auto_gain):
            raise CameraError("Unable to set gain manually (cannot disable auto gain)")

        if node_auto_gain.GetIntValue() != node_auto_gain_off.GetValue():
            self.auto_gain_mode = PySpin.CEnumEntryPtr(node_auto_gain.GetCurrentEntry()).GetValue()

        node_auto_gain.SetIntValue(node_auto_gain_off.GetValue())

        node_gain = PySpin.CFloatPtr(self.nodemap.GetNode("Gain"))

        if not PySpin.IsWritable(node_gain):
            raise CameraError("Unable to set gain manually after disabling auto gain")

        self.analog_gain = analog_gain
        node_gain.SetValue(analog_gain)

    def get_analog_gain(self) -> float:
        """Returns gain in the same units as set_analog_gain."""
        return self.analog_gain

    def get_gain_range(self) -> CameraGainRange:
        """Returns the gain range, and minimum gain step, for this camera."""
        return CameraGainRange(min_gain=self.GAIN_MIN, max_gain=self.GAIN_MAX, gain_step=self.GAIN_STEP)

    def get_white_balance_gains(self) -> Tuple[float, float, float]:
        """Returns the (R, G, B) white balance gains."""
        self.nodemap = self.camera.GetNodeMap()
        node_balance_white_auto = PySpin.CEnumerationPtr(self.nodemap.GetNode("BalanceWhiteAuto"))
        # node_balance_white_auto_options = [PySpin.CEnumEntryPtr(entry).GetName() for entry in node_balance_white_auto.GetEntries()]
        # print("WB Auto options: "+str(node_balance_white_auto_options))

        node_balance_ratio_select = PySpin.CEnumerationPtr(self.nodemap.GetNode("BalanceRatioSelector"))
        # node_balance_ratio_select_options = [PySpin.CEnumEntryPtr(entry).GetName() for entry in node_balance_ratio_select.GetEntries()]
        # print("Balance Ratio Select options: "+str(node_balance_ratio_select_options))
        """
        node_balance_profile = PySpin.CEnumerationPtr(self.nodemap.GetNode("BalanceWhiteAutoProfile"))
        node_balance_profile_options= [PySpin.CEnumEntryPtr(entry).GetName() for entry in node_balance_profile.GetEntries()]
        print("WB Auto Profile options: "+str(node_balance_profile_options))
        """
        node_balance_white_auto_off = PySpin.CEnumEntryPtr(node_balance_white_auto.GetEntryByName("Off"))
        if not PySpin.IsReadable(node_balance_white_auto) or not PySpin.IsReadable(node_balance_white_auto_off):
            print("Unable to check if white balance is auto or not")

        elif (
            PySpin.IsWritable(node_balance_white_auto)
            and node_balance_white_auto.GetIntValue() == node_balance_white_auto_off.GetValue()
        ):
            if self.auto_wb_mode is not None:
                node_balance_white_auto.SetIntValue(self.auto_wb_mode)
            else:
                node_balance_white_continuous = PySpin.CEnumEntryPtr(
                    node_balance_white_auto.GetEntryByName("Continuous")
                )
                if PySpin.IsReadable(node_balance_white_continuous):
                    node_balance_white_auto.SetIntValue(node_balance_white_continuous.GetValue())
                else:
                    print("Cannot turn on auto white balance in continuous mode")
                    node_balance_white_once = PySpin.CEnumEntryPtr(node_balance_white_auto.GetEntry("Once"))
                    if PySpin.IsReadable(node_balance_white_once):
                        node_balance_white_auto.SetIntValue(node_balance_white_once.GetValue())
                    else:
                        print("Cannot turn on auto white balance in Once mode")
        else:
            print("Cannot turn on auto white balance, or auto white balance is already on")

        balance_ratio_red = PySpin.CEnumEntryPtr(node_balance_ratio_select.GetEntryByName("Red"))
        balance_ratio_green = PySpin.CEnumEntryPtr(node_balance_ratio_select.GetEntryByName("Green"))
        balance_ratio_blue = PySpin.CEnumEntryPtr(node_balance_ratio_select.GetEntryByName("Blue"))
        node_balance_ratio = PySpin.CFloatPtr(self.nodemap.GetNode("BalanceRatio"))
        if (
            not PySpin.IsWritable(node_balance_ratio_select)
            or not PySpin.IsReadable(balance_ratio_red)
            or not PySpin.IsReadable(balance_ratio_green)
            or not PySpin.IsReadable(balance_ratio_blue)
        ):
            print("Unable to move balance ratio selector")
            return (0, 0, 0)

        node_balance_ratio_select.SetIntValue(balance_ratio_red.GetValue())
        if not PySpin.IsReadable(node_balance_ratio):
            print("Unable to read balance ratio for red")
            awb_r = 0
        else:
            awb_r = node_balance_ratio.GetValue()

        node_balance_ratio_select.SetIntValue(balance_ratio_green.GetValue())
        if not PySpin.IsReadable(node_balance_ratio):
            print("Unable to read balance ratio for green")
            awb_g = 0
        else:
            awb_g = node_balance_ratio.GetValue()

        node_balance_ratio_select.SetIntValue(balance_ratio_blue.GetValue())
        if not PySpin.IsReadable(node_balance_ratio):
            print("Unable to read balance ratio for blue")
            awb_b = 0
        else:
            awb_b = node_balance_ratio.GetValue()

        return (awb_r, awb_g, awb_b)

    def set_white_balance_gains(self, red_gain: float, green_gain: float, blue_gain: float):
        """Set the (R, G, B) white balance gains. Disables auto WB."""
        self.nodemap = self.camera.GetNodeMap()
        node_balance_white_auto = PySpin.CEnumerationPtr(self.nodemap.GetNode("BalanceWhiteAuto"))
        node_balance_ratio_select = PySpin.CEnumerationPtr(self.nodemap.GetNode("BalanceRatioSelector"))
        node_balance_white_auto_off = PySpin.CEnumEntryPtr(node_balance_white_auto.GetEntryByName("Off"))
        if not PySpin.IsReadable(node_balance_white_auto) or not PySpin.IsReadable(node_balance_white_auto_off):
            self._log.warning("Unable to check if white balance is auto or not")
        elif node_balance_white_auto.GetIntValue() != node_balance_white_auto_off.GetValue():
            self.auto_wb_value = node_balance_white_auto.GetIntValue()
            if PySpin.IsWritable(node_balance_white_auto):
                node_balance_white_auto.SetIntValue(node_balance_white_auto_off.GetValue())
            else:
                self._log.warning("Cannot turn off auto WB")

        balance_ratio_red = PySpin.CEnumEntryPtr(node_balance_ratio_select.GetEntryByName("Red"))
        balance_ratio_green = PySpin.CEnumEntryPtr(node_balance_ratio_select.GetEntryByName("Green"))
        balance_ratio_blue = PySpin.CEnumEntryPtr(node_balance_ratio_select.GetEntryByName("Blue"))
        node_balance_ratio = PySpin.CFloatPtr(self.nodemap.GetNode("BalanceRatio"))
        if (
            not PySpin.IsWritable(node_balance_ratio_select)
            or not PySpin.IsReadable(balance_ratio_red)
            or not PySpin.IsReadable(balance_ratio_green)
            or not PySpin.IsReadable(balance_ratio_blue)
        ):
            raise CameraError("Unable to move balance ratio selector")

        node_balance_ratio_select.SetIntValue(balance_ratio_red.GetValue())
        if not PySpin.IsWritable(node_balance_ratio):
            raise CameraError("Unable to write balance ratio for red")
        node_balance_ratio.SetValue(red_gain)

        node_balance_ratio_select.SetIntValue(balance_ratio_green.GetValue())
        if not PySpin.IsWritable(node_balance_ratio):
            raise CameraError("Unable to write balance ratio for green")
        node_balance_ratio.SetValue(green_gain)

        node_balance_ratio_select.SetIntValue(balance_ratio_blue.GetValue())
        if not PySpin.IsWritable(node_balance_ratio):
            raise CameraError("Unable to write balance ratio for blue")
        node_balance_ratio.SetValue(blue_gain)

    def set_auto_white_balance_gains(self, on: bool):
        """Turn auto white balance on or off."""
        self.nodemap = self.camera.GetNodeMap()
        node_balance_white_auto = PySpin.CEnumerationPtr(self.nodemap.GetNode("BalanceWhiteAuto"))

        if on:
            # Try continuous mode first
            node_balance_white_continuous = PySpin.CEnumEntryPtr(node_balance_white_auto.GetEntryByName("Continuous"))
            if PySpin.IsReadable(node_balance_white_continuous) and PySpin.IsWritable(node_balance_white_auto):
                node_balance_white_auto.SetIntValue(node_balance_white_continuous.GetValue())
            else:
                # Fallback to Once mode
                node_balance_white_once = PySpin.CEnumEntryPtr(node_balance_white_auto.GetEntryByName("Once"))
                if PySpin.IsReadable(node_balance_white_once) and PySpin.IsWritable(node_balance_white_auto):
                    node_balance_white_auto.SetIntValue(node_balance_white_once.GetValue())
                else:
                    raise CameraError("Cannot turn on auto white balance")
        else:
            # Turn off auto WB
            node_balance_white_auto_off = PySpin.CEnumEntryPtr(node_balance_white_auto.GetEntryByName("Off"))
            if PySpin.IsReadable(node_balance_white_auto_off) and PySpin.IsWritable(node_balance_white_auto):
                node_balance_white_auto.SetIntValue(node_balance_white_auto_off.GetValue())
            else:
                raise CameraError("Cannot turn off auto white balance")

    def set_reverse_x(self, value):
        self.nodemap = self.camera.GetNodeMap()
        node_reverse_x = PySpin.CBooleanPtr(self.nodemap.GetNode("ReverseX"))
        if not PySpin.IsWritable(node_reverse_x):
            print("Can't write to reverse X node")
            return
        else:
            node_reverse_x.SetValue(bool(value))

    def set_reverse_y(self, value):
        self.nodemap = self.camera.GetNodeMap()
        node_reverse_y = PySpin.CBooleanPtr(self.nodemap.GetNode("ReverseY"))
        if not PySpin.IsWritable(node_reverse_y):
            print("Can't write to reverse Y node")
            return
        else:
            node_reverse_y.SetValue(bool(value))

    def start_streaming(self):
        """Start camera frame streaming."""
        if not self.is_streaming:
            try:
                # Register the event handler for callbacks
                if not self.callback_is_enabled:
                    self.camera.RegisterEventHandler(self.image_event_handler)
                    self.callback_is_enabled = True
                self.camera.BeginAcquisition()
            except PySpin.SpinnakerException as ex:
                raise CameraError(f"Spinnaker exception during start_streaming: {str(ex)}")
        if self.camera.IsStreaming():
            self._log.debug("Camera is streaming")
            self.is_streaming = True
            self._trigger_sent.clear()

    def stop_streaming(self):
        """Stop camera frame streaming."""
        if self.is_streaming:
            try:
                if self.callback_is_enabled:
                    self.camera.UnregisterEventHandler(self.image_event_handler)
                    self.callback_is_enabled = False
                self.camera.EndAcquisition()
            except PySpin.SpinnakerException as ex:
                raise CameraError(f"Spinnaker exception during stop_streaming: {str(ex)}")
        if not self.camera.IsStreaming():
            self._log.debug("Camera is not streaming")
            self.is_streaming = False
            self._trigger_sent.clear()

    def get_is_streaming(self):
        """Returns whether the camera is currently streaming."""
        return self.is_streaming

    # Black level methods
    def set_black_level(self, black_level: float):
        """Sets the black level of captured images."""
        raise NotImplementedError("Black level control not implemented for FLIR cameras")

    def get_black_level(self) -> float:
        """Gets the black level set on the camera."""
        raise NotImplementedError("Black level control not implemented for FLIR cameras")

    def set_pixel_format(self, pixel_format: CameraPixelFormat, convert_if_not_native=False):
        """Set the pixel format of the camera."""
        # Convert enum to string if needed
        if isinstance(pixel_format, CameraPixelFormat):
            pixel_format_str = pixel_format.value
        else:
            pixel_format_str = str(pixel_format)

        with self._pause_streaming():
            self.nodemap = self.camera.GetNodeMap()

            node_pixel_format = PySpin.CEnumerationPtr(self.nodemap.GetNode("PixelFormat"))
            node_adc_bit_depth = PySpin.CEnumerationPtr(self.nodemap.GetNode("AdcBitDepth"))

            if PySpin.IsWritable(node_pixel_format) and PySpin.IsWritable(node_adc_bit_depth):
                pixel_selection = None
                pixel_size_byte = None
                adc_bit_depth = None
                fallback_pixel_selection = None
                conversion_pixel_format = None
                if pixel_format_str == "MONO8":
                    pixel_selection = PySpin.CEnumEntryPtr(node_pixel_format.GetEntryByName("Mono8"))
                    conversion_pixel_format = PySpin.PixelFormat_Mono8
                    pixel_size_byte = 1
                    adc_bit_depth = PySpin.CEnumEntryPtr(node_adc_bit_depth.GetEntryByName("Bit10"))
                if pixel_format_str == "MONO10":
                    pixel_selection = PySpin.CEnumEntryPtr(node_pixel_format.GetEntryByName("Mono10"))
                    fallback_pixel_selection = PySpin.CEnumEntryPtr(node_pixel_format.GetEntryByName("Mono10p"))
                    conversion_pixel_format = PySpin.PixelFormat_Mono8
                    pixel_size_byte = 1
                    adc_bit_depth = PySpin.CEnumEntryPtr(node_adc_bit_depth.GetEntryByName("Bit10"))
                if pixel_format_str == "MONO12":
                    pixel_selection = PySpin.CEnumEntryPtr(node_pixel_format.GetEntryByName("Mono12"))
                    fallback_pixel_selection = PySpin.CEnumEntryPtr(node_pixel_format.GetEntryByName("Mono12p"))
                    conversion_pixel_format = PySpin.PixelFormat_Mono16
                    pixel_size_byte = 2
                    adc_bit_depth = PySpin.CEnumEntryPtr(node_adc_bit_depth.GetEntryByName("Bit12"))
                if pixel_format_str == "MONO14":  # MONO14/16 are aliases of each other, since they both
                    # do ADC at bit depth 14
                    pixel_selection = PySpin.CEnumEntryPtr(node_pixel_format.GetEntryByName("Mono16"))
                    conversion_pixel_format = PySpin.PixelFormat_Mono16
                    pixel_size_byte = 2
                    adc_bit_depth = PySpin.CEnumEntryPtr(node_adc_bit_depth.GetEntryByName("Bit14"))
                if pixel_format_str == "MONO16":
                    pixel_selection = PySpin.CEnumEntryPtr(node_pixel_format.GetEntryByName("Mono16"))
                    conversion_pixel_format = PySpin.PixelFormat_Mono16
                    pixel_size_byte = 2
                    adc_bit_depth = PySpin.CEnumEntryPtr(node_adc_bit_depth.GetEntryByName("Bit14"))
                if pixel_format_str == "BAYER_RG8":
                    pixel_selection = PySpin.CEnumEntryPtr(node_pixel_format.GetEntryByName("BayerRG8"))
                    conversion_pixel_format = PySpin.PixelFormat_BayerRG8
                    pixel_size_byte = 1
                    adc_bit_depth = PySpin.CEnumEntryPtr(node_adc_bit_depth.GetEntryByName("Bit10"))
                if pixel_format_str == "BAYER_RG12":
                    pixel_selection = PySpin.CEnumEntryPtr(node_pixel_format.GetEntryByName("BayerRG12"))
                    conversion_pixel_format = PySpin.PixelFormat_BayerRG12
                    pixel_size_byte = 2
                    adc_bit_depth = PySpin.CEnumEntryPtr(node_adc_bit_depth.GetEntryByName("Bit12"))

                if pixel_selection is not None and adc_bit_depth is not None:
                    if PySpin.IsReadable(pixel_selection):
                        node_pixel_format.SetIntValue(pixel_selection.GetValue())
                        self.pixel_size_byte = pixel_size_byte
                        self.pixel_format = pixel_format_str
                        self.convert_pixel_format = False
                        if PySpin.IsReadable(adc_bit_depth):
                            node_adc_bit_depth.SetIntValue(adc_bit_depth.GetValue())
                    elif PySpin.IsReadable(fallback_pixel_selection):
                        node_pixel_format.SetIntValue(fallback_pixel_selection.GetValue())
                        self.pixel_size_byte = pixel_size_byte
                        self.pixel_format = pixel_format_str
                        self.conversion_pixel_format = conversion_pixel_format
                        self.convert_pixel_format = True
                        if PySpin.IsReadable(adc_bit_depth):
                            node_adc_bit_depth.SetIntValue(adc_bit_depth.GetValue())
                    else:
                        self.convert_pixel_format = convert_if_not_native
                        if convert_if_not_native:
                            self.conversion_pixel_format = conversion_pixel_format
                        self._log.warning("Pixel format not available for this camera")
                        if PySpin.IsReadable(adc_bit_depth):
                            node_adc_bit_depth.SetIntValue(adc_bit_depth.GetValue())
                            self._log.info("Still able to set ADC bit depth to " + adc_bit_depth.GetSymbolic())
                else:
                    raise ValueError(f"Pixel format {pixel_format_str} not implemented for FLIR camera")
            else:
                raise CameraError("pixel format is not writable")

            # update the exposure delay and strobe delay
            self.exposure_delay_us = self.exposure_delay_us_8bit * self.pixel_size_byte
            self.strobe_delay_us = self.exposure_delay_us + self.row_period_us * self.pixel_size_byte * (
                self.row_numbers - 1
            )
        # A format change changes the readout the global-reset readiness window waits out.
        self._refresh_global_reset_readout()

    def get_pixel_format(self) -> CameraPixelFormat:
        """Returns the current pixel format."""
        if self.pixel_format:
            try:
                return CameraPixelFormat(self.pixel_format)
            except ValueError:
                self._log.warning(f"Unknown pixel format {self.pixel_format}, returning MONO8")
                return CameraPixelFormat.MONO8
        return CameraPixelFormat.MONO8

    def get_available_pixel_formats(self) -> Sequence[CameraPixelFormat]:
        """Returns the list of pixel formats supported by the camera."""
        return [
            CameraPixelFormat.MONO8,
            CameraPixelFormat.MONO10,
            CameraPixelFormat.MONO12,
            CameraPixelFormat.MONO14,
            CameraPixelFormat.MONO16,
            CameraPixelFormat.BAYER_RG8,
            CameraPixelFormat.BAYER_RG12,
        ]

    def set_frame_format(self, frame_format: CameraFrameFormat):
        """Set the frame format. FLIR cameras only support RAW."""
        if frame_format != CameraFrameFormat.RAW:
            raise ValueError("Only the RAW frame format is supported by FLIR cameras.")
        return True

    def get_frame_format(self) -> CameraFrameFormat:
        """Returns the current frame format."""
        return CameraFrameFormat.RAW

    def get_resolution(self) -> Tuple[int, int]:
        """Returns the maximum resolution of the camera under the current binning setting."""
        return (self.Width, self.Height)

    def set_binning(self, binning_factor_x: int, binning_factor_y: int):
        """Set the binning factor of the camera."""
        # FLIR cameras typically handle binning through the Spinnaker API
        # For now, only support 1x1 binning (no binning)
        if binning_factor_x != 1 or binning_factor_y != 1:
            raise NotImplementedError("Binning has not been implemented for this FLIR camera yet.")

    def get_binning(self) -> Tuple[int, int]:
        """Return the (binning_factor_x, binning_factor_y) of the camera right now."""
        return (1, 1)

    def get_binning_options(self) -> Sequence[Tuple[int, int]]:
        """Return the list of binning options supported by the camera."""
        return [(1, 1)]

    def get_pixel_size_unbinned_um(self) -> float:
        """Returns the pixel size without binning in microns."""
        return self.PIXEL_SIZE_UM

    def get_pixel_size_binned_um(self) -> float:
        """Returns the pixel size after binning in microns."""
        binning = self.get_binning()
        return self.PIXEL_SIZE_UM * binning[0]

    def _set_enum(self, node_name: str, entry_name: str) -> None:
        node = PySpin.CEnumerationPtr(self.nodemap.GetNode(node_name))
        entry = PySpin.CEnumEntryPtr(node.GetEntryByName(entry_name))
        if not PySpin.IsWritable(node) or not PySpin.IsReadable(entry):
            raise CameraError(f"Cannot set {node_name} to {entry_name}")
        node.SetIntValue(entry.GetValue())

    def _read_enum(self, node_name: str) -> str:
        node = PySpin.CEnumerationPtr(self.nodemap.GetNode(node_name))
        if not PySpin.IsReadable(node):
            raise CameraError(f"Cannot read {node_name}")
        return PySpin.CEnumEntryPtr(node.GetCurrentEntry()).GetSymbolic()

    def _set_bool(self, node_name: str, value: bool) -> None:
        node = PySpin.CBooleanPtr(self.nodemap.GetNode(node_name))
        if not PySpin.IsWritable(node):
            raise CameraError(f"Cannot set {node_name}")
        node.SetValue(value)

    def _remember(self, node_name: str) -> None:
        """Record a node's current value for the restore on leaving hardware trigger mode, once per entry.

        Only the first reading is kept: on a second entry the node already holds this driver's value, and the
        camera's own value is the one to put back.
        """
        if node_name in self._restore_on_leave:
            return
        node = self.nodemap.GetNode(node_name)
        if not PySpin.IsReadable(node):
            raise CameraError(f"Cannot read {node_name}")
        if node.GetPrincipalInterfaceType() == PySpin.intfIBoolean:
            self._restore_on_leave[node_name] = bool(PySpin.CBooleanPtr(node).GetValue())
        else:
            self._restore_on_leave[node_name] = self._read_enum(node_name)

    def _restore_hardware_trigger_nodes(self) -> None:
        """Write back every node this driver changed for hardware trigger mode, to the value read before, in the
        reverse of the order they were changed (TriggerWidth needs a level activation, so Timed goes back before
        RisingEdge). Nothing remembered (opt-ins off, EDGE) means nothing is written."""
        for node_name, value in reversed(list(self._restore_on_leave.items())):
            if isinstance(value, bool):
                self._set_bool(node_name, value)
            else:
                self._set_enum(node_name, value)
        self._restore_on_leave.clear()

    def _level_trigger_active(self) -> bool:
        """True while the TriggerWidth node set is in effect on the camera: the driver's own record, not the
        setting plus the trigger mode, so after a rolled-back setup ExposureTime is written again."""
        return "ExposureMode" in self._restore_on_leave

    def _hardware_trigger_setup_is_opt_in(self) -> bool:
        """Whether a non-default trigger setting takes part in the hardware trigger switch. Only then does the
        switch run under a rollback; with everything at its default it is today's code path and today's errors."""
        return (
            _def.HARDWARE_TRIGGER_MODE == HardwareTriggerMode.LEVEL
            or bool(_def.CAMERA_TRIGGER_READY_OUTPUT)
            or _def.FLIR_TRIGGER_INPUT_LINE != "Line2"
        )

    def _configure_hardware_trigger(self) -> None:
        """What a hardware trigger switch sets: TriggerMode On, the trigger input line, the EDGE or LEVEL trigger
        nodes, and the driver's own mode record. The EDGE path is today's writes in today's order."""
        if _def.HARDWARE_TRIGGER_MODE == HardwareTriggerMode.LEVEL:
            # TriggerMode, TriggerSource and TriggerActivation are the selected trigger's: select it first.
            self._remember("TriggerSelector")
            self._set_enum("TriggerSelector", "FrameStart")

        node_trigger_mode = PySpin.CEnumerationPtr(self.nodemap.GetNode("TriggerMode"))
        node_trigger_mode_on = PySpin.CEnumEntryPtr(node_trigger_mode.GetEntryByName("On"))
        if not PySpin.IsWritable(node_trigger_mode) or not PySpin.IsReadable(node_trigger_mode_on):
            raise CameraError("Cannot toggle TriggerMode to On")
        node_trigger_mode.SetIntValue(node_trigger_mode_on.GetValue())

        node_trigger_source = PySpin.CEnumerationPtr(self.nodemap.GetNode("TriggerSource"))
        node_trigger_source_line = PySpin.CEnumEntryPtr(
            node_trigger_source.GetEntryByName(_def.FLIR_TRIGGER_INPUT_LINE)
        )
        if not PySpin.IsWritable(node_trigger_source) or not PySpin.IsReadable(node_trigger_source_line):
            raise CameraError(f"Cannot set TriggerSource to {_def.FLIR_TRIGGER_INPUT_LINE}")
        node_trigger_source.SetIntValue(node_trigger_source_line.GetValue())

        if _def.HARDWARE_TRIGGER_MODE == HardwareTriggerMode.LEVEL:
            for node_name, entry_name in LEVEL_TRIGGER_NODES[1:]:
                if node_name == "ExposureMode":
                    # TriggerWidth needs auto exposure off. Squid turns it off in every mode anyway (set_exposure_time),
                    # so it is not remembered: Off is where this driver always leaves it.
                    self._set_enum("ExposureAuto", "Off")
                self._remember(node_name)
                self._set_enum(node_name, entry_name)
            # The frame rate limiter would hold off a trigger; the controller paces the frames.
            self._remember("AcquisitionFrameRateEnable")
            self._set_bool("AcquisitionFrameRateEnable", False)
        else:
            # Set trigger activation to rising edge
            node_trigger_activation = PySpin.CEnumerationPtr(self.nodemap.GetNode("TriggerActivation"))
            node_trigger_activation_rising = PySpin.CEnumEntryPtr(node_trigger_activation.GetEntryByName("RisingEdge"))
            if not PySpin.IsWritable(node_trigger_activation) or not PySpin.IsReadable(node_trigger_activation_rising):
                raise CameraError("Cannot set trigger activation mode to RisingEdge")
            node_trigger_activation.SetIntValue(node_trigger_activation_rising.GetValue())

        self.frame_ID_offset_hardware_trigger = None
        self.trigger_mode = TriggerMode.HARDWARE
        # Before _set_acquisition_mode_imp's exposure refresh, so the strobe delay pushed to the controller is the
        # global-reset one and not the rolling-shutter one. A no-op with the opt-in off.
        self._apply_global_reset_mode()
        self._apply_trigger_ready_output()
        self._refresh_global_reset_readout()

    def _restore_trigger_nodes_before_close(self) -> None:
        """Leave the camera as this driver found it: node state survives DeInit until power-off, and a camera left in
        TriggerWidth / GlobalReset cannot have its exposure set by the next session. Writes nothing when nothing
        was changed (opt-ins off, EDGE). Logged, not raised: close must still release the camera."""
        if not self._restore_on_leave:
            return
        try:
            if self.get_is_streaming():
                self.stop_streaming()
            self._set_enum("TriggerMode", "Off")
            self._restore_hardware_trigger_nodes()
        except Exception as ex:
            self._log.error(f"Could not put the camera's trigger nodes back on close: {ex}")

    def _restore_previous_mode(self, previous: Optional[TriggerMode], setup_error: BaseException) -> None:
        """Put the camera back in `previous` after a hardware trigger setup failed part way.

        TriggerMode may be On and some of the LEVEL nodes written; left so, the camera would take triggers with
        timing it never confirmed. The previous mode's trigger nodes go back first, then the remembered nodes (the
        same order as leaving hardware trigger mode, and as the base drivers' rollback), then the exposure (and, in
        hardware trigger mode, the strobe) for that mode. Never raises: a rollback failure is logged with the
        original error, which the caller re-raises.
        """
        # Cleared before anything is put back: a restore that fails half way must not leave a record that says
        # global reset for a sensor that is not in it.
        self._global_reset_verified = False
        try:
            if previous == TriggerMode.SOFTWARE:
                self._set_enum("TriggerMode", "On")
                self._set_enum("TriggerSource", "Software")
            elif previous == TriggerMode.HARDWARE:
                self._set_enum("TriggerMode", "On")
                self._set_enum("TriggerSource", _def.FLIR_TRIGGER_INPUT_LINE)
            else:  # CONTINUOUS, or never switched by this driver: the camera's power-on state
                self._set_enum("TriggerMode", "Off")
            self._restore_hardware_trigger_nodes()
            self.trigger_mode = previous
            self._refresh_global_reset_readout()
            self.update_camera_exposure_time()
        except Exception as rollback_error:
            self._log.error(
                f"Could not put the camera back in its previous trigger mode: {rollback_error}. "
                f"Original error: {setup_error}"
            )

    def _set_acquisition_mode_imp(self, acquisition_mode: CameraAcquisitionMode):
        """Set the acquisition mode of the camera."""
        with self._pause_streaming():
            # Unconfirmed from here on, whatever this switch does: only a global reset read-back sets it again.
            self._global_reset_verified = False
            self.nodemap = self.camera.GetNodeMap()
            node_trigger_mode = PySpin.CEnumerationPtr(self.nodemap.GetNode("TriggerMode"))

            if acquisition_mode == CameraAcquisitionMode.CONTINUOUS:
                node_trigger_mode_off = PySpin.CEnumEntryPtr(node_trigger_mode.GetEntryByName("Off"))
                if not PySpin.IsWritable(node_trigger_mode) or not PySpin.IsReadable(node_trigger_mode_off):
                    raise CameraError("Cannot toggle TriggerMode to Off")
                node_trigger_mode.SetIntValue(node_trigger_mode_off.GetValue())
                self.trigger_mode = TriggerMode.CONTINUOUS
                self._restore_hardware_trigger_nodes()
                self._refresh_global_reset_readout()

            elif acquisition_mode == CameraAcquisitionMode.SOFTWARE_TRIGGER:
                node_trigger_mode_on = PySpin.CEnumEntryPtr(node_trigger_mode.GetEntryByName("On"))
                if not PySpin.IsWritable(node_trigger_mode) or not PySpin.IsReadable(node_trigger_mode_on):
                    raise CameraError("Cannot toggle TriggerMode to On")
                node_trigger_mode.SetIntValue(node_trigger_mode_on.GetValue())

                node_trigger_source = PySpin.CEnumerationPtr(self.nodemap.GetNode("TriggerSource"))
                node_trigger_source_software = PySpin.CEnumEntryPtr(node_trigger_source.GetEntryByName("Software"))
                if not PySpin.IsWritable(node_trigger_source) or not PySpin.IsReadable(node_trigger_source_software):
                    raise CameraError("Cannot set Trigger source to Software")
                node_trigger_source.SetIntValue(node_trigger_source_software.GetValue())
                self.trigger_mode = TriggerMode.SOFTWARE
                self._restore_hardware_trigger_nodes()
                self._refresh_global_reset_readout()

            elif acquisition_mode == CameraAcquisitionMode.HARDWARE_TRIGGER:
                previous = self.trigger_mode
                if self._hardware_trigger_setup_is_opt_in():
                    # The setup can fail after TriggerMode changed; then the previous mode is put back before the
                    # error leaves. With every trigger setting at its default this is today's unguarded path.
                    try:
                        self._configure_hardware_trigger()
                    except Exception as setup_error:
                        self._restore_previous_mode(previous, setup_error)
                        raise
                else:
                    self._configure_hardware_trigger()

            else:
                raise ValueError(f"Unsupported acquisition mode: {acquisition_mode}")

            self.update_camera_exposure_time()
        return True

    def get_acquisition_mode(self) -> CameraAcquisitionMode:
        """Returns the current acquisition mode."""
        if self.trigger_mode == TriggerMode.CONTINUOUS:
            return CameraAcquisitionMode.CONTINUOUS
        elif self.trigger_mode == TriggerMode.SOFTWARE:
            return CameraAcquisitionMode.SOFTWARE_TRIGGER
        elif self.trigger_mode == TriggerMode.HARDWARE:
            return CameraAcquisitionMode.HARDWARE_TRIGGER
        else:
            # Default to continuous if not set
            return CameraAcquisitionMode.CONTINUOUS

    def _send_trigger_imp(self, illumination_time: Optional[float] = None):
        """Send a trigger to the camera."""
        if not self.get_is_streaming():
            raise CameraError("Camera is not streaming, cannot send trigger")

        if not self.get_ready_for_trigger():
            raise CameraError(
                f"Requested trigger too early (last trigger was {time.time() - self._last_trigger_timestamp} [s] ago), refusing."
            )

        if self.get_acquisition_mode() == CameraAcquisitionMode.HARDWARE_TRIGGER:
            if not self._hw_trigger_fn:
                raise CameraError("In HARDWARE_TRIGGER mode, but no hw trigger function given.")
            self._hw_trigger_fn(illumination_time)
        elif self.get_acquisition_mode() == CameraAcquisitionMode.SOFTWARE_TRIGGER:
            self.nodemap = self.camera.GetNodeMap()
            node_trigger = PySpin.CCommandPtr(self.nodemap.GetNode("TriggerSoftware"))
            if not PySpin.IsWritable(node_trigger):
                raise CameraError("Trigger node not writable")
            node_trigger.Execute()

        self._last_trigger_timestamp = time.time()
        self._trigger_sent.set()

    def _get_ready_for_trigger_imp(self) -> bool:
        """Returns true if the camera is ready for another trigger.

        Runs on the live trigger thread: no SDK call. Under a confirmed global reset the frame time has no
        strobe term, so the readout the sensor still does after the exposure is added to the window.
        """
        window_ms = self.get_total_frame_time() + self._global_reset_readout_ms + 4
        if time.time() - self._last_trigger_timestamp > 1.5 * window_ms / 1000.0:
            self._trigger_sent.clear()
        return not self._trigger_sent.is_set()

    def read_camera_frame(self) -> Optional[CameraFrame]:
        """
        Read a frame from the camera and return it as a CameraFrame object.
        This should be called with the event handler disabled in most cases since the event
        handler will automatically propagate frames to callbacks.
        """
        if not self.camera.IsStreaming():
            self._log.error("Cannot read frame, camera not streaming")
            return None

        try:
            raw_image = self.camera.GetNextImage(1000)
            if raw_image.IsIncomplete():
                self._log.warning(f"Image incomplete with image status {raw_image.GetImageStatus()}")
                raw_image.Release()
                return None

            if self.is_color and "mono" not in self.pixel_format.lower():
                if (
                    "10" in self.pixel_format
                    or "12" in self.pixel_format
                    or "14" in self.pixel_format
                    or "16" in self.pixel_format
                ):
                    rgb_image = self.one_frame_post_processor.Convert(raw_image, PySpin.PixelFormat_RGB16)
                else:
                    rgb_image = self.one_frame_post_processor.Convert(raw_image, PySpin.PixelFormat_RGB8)
                numpy_image = rgb_image.GetNDArray()
                if self.pixel_format == "BAYER_RG12":
                    numpy_image = numpy_image << 4
            else:
                if self.convert_pixel_format:
                    converted_image = self.one_frame_post_processor.Convert(raw_image, self.conversion_pixel_format)
                    numpy_image = converted_image.GetNDArray()
                    if self.conversion_pixel_format == PySpin.PixelFormat_Mono12:
                        numpy_image = numpy_image << 4
                else:
                    try:
                        numpy_image = raw_image.GetNDArray()
                    except PySpin.SpinnakerException:
                        self._log.warning("Encountered problem getting ndarray, falling back to conversion to Mono8")
                        converted_image = self.one_frame_post_processor.Convert(raw_image, PySpin.PixelFormat_Mono8)
                        numpy_image = converted_image.GetNDArray()
                    if self.pixel_format == "MONO12":
                        numpy_image = numpy_image << 4

            # Process frame and create CameraFrame object
            processed_frame = self._process_raw_frame(numpy_image)

            with self._frame_lock:
                self.frame_ID_software = self.frame_ID_software + 1
                self.frame_ID = raw_image.GetFrameID()
                if self.trigger_mode == TriggerMode.HARDWARE:
                    if self.frame_ID_offset_hardware_trigger == None:
                        self.frame_ID_offset_hardware_trigger = self.frame_ID
                    self.frame_ID = self.frame_ID - self.frame_ID_offset_hardware_trigger
                self.timestamp = time.time()

                camera_frame = CameraFrame(
                    frame_id=self.frame_ID,
                    timestamp=self.timestamp,
                    frame=processed_frame,
                    frame_format=self.get_frame_format(),
                    frame_pixel_format=self.get_pixel_format(),
                )
                self.current_frame = camera_frame

            raw_image.Release()

            # Propagate to callbacks
            self._propogate_frame(camera_frame)

            return camera_frame

        except PySpin.SpinnakerException as ex:
            self._log.error(f"Spinnaker exception during read_camera_frame: {str(ex)}")
            return None

    def get_frame_id(self) -> int:
        """Returns the frame id of the current frame."""
        with self._frame_lock:
            return self.frame_ID if self.current_frame else -1

    def set_region_of_interest(self, offset_x: int, offset_y: int, width: int, height: int):
        """Set the region of interest of the camera."""
        with self._pause_streaming():
            self.nodemap = self.camera.GetNodeMap()
            node_width = PySpin.CIntegerPtr(self.nodemap.GetNode("Width"))
            node_height = PySpin.CIntegerPtr(self.nodemap.GetNode("Height"))
            node_width_max = PySpin.CIntegerPtr(self.nodemap.GetNode("WidthMax"))
            node_height_max = PySpin.CIntegerPtr(self.nodemap.GetNode("HeightMax"))
            node_offset_x = PySpin.CIntegerPtr(self.nodemap.GetNode("OffsetX"))
            node_offset_y = PySpin.CIntegerPtr(self.nodemap.GetNode("OffsetY"))

            # update the camera setting
            if PySpin.IsWritable(node_width):
                node_min = node_width.GetMin()
                node_inc = node_width.GetInc()
                diff = width - node_min
                num_incs = diff // node_inc
                width = node_min + num_incs * node_inc
                self.Width = width
                node_width.SetValue(min(max(int(width), 0), node_width_max.GetValue()))
            else:
                raise CameraError("Width is not implemented or not writable")

            # update the camera setting
            if PySpin.IsWritable(node_height):
                node_min = node_height.GetMin()
                node_inc = node_height.GetInc()
                diff = height - node_min
                num_incs = diff // node_inc
                height = node_min + num_incs * node_inc

                self.Height = height
                node_height.SetValue(min(max(int(height), 0), node_height_max.GetValue()))
            else:
                raise CameraError("Height is not implemented or not writable")

            # update the camera setting
            if PySpin.IsWritable(node_offset_x):
                node_min = node_offset_x.GetMin()
                node_max = node_offset_x.GetMax()
                node_inc = node_offset_x.GetInc()
                diff = offset_x - node_min
                num_incs = diff // node_inc
                offset_x = node_min + num_incs * node_inc

                self.OffsetX = offset_x
                node_offset_x.SetValue(min(int(offset_x), node_max))
            else:
                raise CameraError("OffsetX is not implemented or not writable")

            # update the camera setting
            if PySpin.IsWritable(node_offset_y):
                node_min = node_offset_y.GetMin()
                node_max = node_offset_y.GetMax()
                node_inc = node_offset_y.GetInc()
                diff = offset_y - node_min
                num_incs = diff // node_inc
                offset_y = node_min + num_incs * node_inc

                self.OffsetY = offset_y
                node_offset_y.SetValue(min(int(offset_y), node_max))
            else:
                raise CameraError("OffsetY is not implemented or not writable")

    def get_region_of_interest(self) -> Tuple[int, int, int, int]:
        """Returns the region of interest as a tuple of (x corner, y corner, width, height)."""
        return (self.OffsetX, self.OffsetY, self.Width, self.Height)

    def set_temperature(self, temperature_deg_c: Optional[float]):
        """Set the desired temperature of the camera in degrees C."""
        raise NotImplementedError("Temperature control not implemented for FLIR cameras")

    def get_temperature(self) -> float:
        """Get the current temperature of the camera in deg C."""
        raise NotImplementedError("Temperature reading not implemented for FLIR cameras")

    def set_temperature_reading_callback(self, callback: Callable):
        """Set the callback to be called when the temperature reading changes."""
        raise NotImplementedError("Temperature reading callback not implemented for FLIR cameras")

    def reset_camera_acquisition_counter(self):
        self.nodemap = self.camera.GetNodeMap()
        node_counter_event_source = PySpin.CEnumerationPtr(self.nodemap.GetNode("CounterEventSource"))
        node_counter_event_source_line2 = PySpin.CEnumEntryPtr(node_counter_event_source.GetEntryByName("Line2"))
        if PySpin.IsWritable(node_counter_event_source) and PySpin.IsReadable(node_counter_event_source_line2):
            node_counter_event_source.SetIntValue(node_counter_event_source_line2.GetValue())
        else:
            print("CounterEventSource is not implemented or not writable, or Line 2 is not an option")

        node_counter_reset = PySpin.CCommandPtr(self.nodemap.GetNode("CounterReset"))

        if PySpin.IsImplemented(node_counter_reset) and PySpin.IsWritable(node_counter_reset):
            node_counter_reset.Execute()
        else:
            print("CounterReset is not implemented")

    def set_line3_to_strobe(self):  # FLIR cams don't have the right Line layout for this
        # self.camera.StrobeSwitch.set(gx.GxSwitchEntry.ON)
        # self.nodemap = self.camera.GetNodeMap()

        # node_line_selector = PySpin.CEnumerationPtr(self.nodemap.GetNode('LineSelector'))

        # node_line3 = PySpin.CEnumEntryPtr(node_line_selector.GetEntryByName('Line3'))

        # self.camera.LineSelector.set(gx.GxLineSelectorEntry.LINE3)
        # self.camera.LineMode.set(gx.GxLineModeEntry.OUTPUT)
        # self.camera.LineSource.set(gx.GxLineSourceEntry.STROBE)
        pass

    def set_line3_to_exposure_active(self):  # BlackFly cam has no output on Line 3
        # self.camera.StrobeSwitch.set(gx.GxSwitchEntry.ON)
        # self.camera.LineSelector.set(gx.GxLineSelectorEntry.LINE3)
        # self.camera.LineMode.set(gx.GxLineModeEntry.OUTPUT)
        # self.camera.LineSource.set(gx.GxLineSourceEntry.EXPOSURE_ACTIVE)
        pass

    def __del__(self):
        try:
            self.stop_streaming()
            self.camera.DeInit()
            del self.camera
        except AttributeError:
            pass
        self.camera_list.Clear()
        self.py_spin_system.ReleaseInstance()
