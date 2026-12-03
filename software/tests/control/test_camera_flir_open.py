"""The FLIR driver can be opened and closed through its real constructor, and reports colour from its pixel format.

No camera and no Spinnaker SDK: a small fake ``PySpin`` module is installed before the driver is imported. It is
just enough for __init__ / _open_camera / close(); every node answers with a plausible value and accepts writes.
"""

import sys
import types
from typing import Dict

from squid.config import CameraConfig, CameraPixelFormat, CameraVariant


class _Entry:
    def __init__(self, name: str, value: int):
        self.name, self.value, self.readable = name, value, True

    def GetValue(self) -> int:
        return self.value

    def GetSymbolic(self) -> str:
        return self.name


class _Node:
    """One GenICam node of any interface type: integer/float/bool value, or an enumeration whose entries are made
    on demand (entry value = order of first use)."""

    def __init__(self, name: str, value):
        self.name, self.value = name, value
        self.readable = self.writable = True
        self._entries: Dict[str, _Entry] = {}

    # value nodes
    def GetValue(self):
        return self.value

    def SetValue(self, value):
        self.value = value

    def GetMin(self):
        return 0

    def GetMax(self):
        return 1 << 20

    def GetInc(self):
        return 1

    # enumeration nodes
    def GetEntryByName(self, name: str) -> _Entry:
        return self._entries.setdefault(name, _Entry(name, len(self._entries)))

    def GetIntValue(self) -> int:
        return self.value if isinstance(self.value, int) else 0

    def SetIntValue(self, value: int):
        self.value = value

    def GetCurrentEntry(self) -> _Entry:
        for entry in self._entries.values():
            if entry.value == self.GetIntValue():
                return entry
        return _Entry("Off", 0)


_DEFAULTS = {
    "Width": 3072,
    "Height": 2048,
    "SensorWidth": 3072,
    "SensorHeight": 2048,
    "WidthMax": 3072,
    "HeightMax": 2048,
    "OffsetX": 0,
    "OffsetY": 0,
    "ExposureTime": 20000.0,
    "DeviceLinkThroughputLimit": 1000,
    "AcquisitionFrameRate": 30.0,
}


class _Nodemap:
    def __init__(self):
        self._nodes: Dict[str, _Node] = {}

    def GetNode(self, name: str) -> _Node:
        return self._nodes.setdefault(name, _Node(name, _DEFAULTS.get(name, 0)))


class _Camera:
    def __init__(self):
        self._nodemap = _Nodemap()
        self.deinit_calls = 0

    def GetNodeMap(self) -> _Nodemap:
        return self._nodemap

    def Init(self):
        pass

    def DeInit(self):
        self.deinit_calls += 1

    def IsStreaming(self) -> bool:
        return False


class _CameraList:
    def __init__(self, camera: _Camera):
        self._camera = camera

    def Clear(self):
        pass

    def GetSize(self) -> int:
        return 1

    def GetByIndex(self, index: int) -> _Camera:
        return self._camera

    def GetBySerial(self, serial: str) -> _Camera:
        return self._camera


class _System:
    cameras: _CameraList = None  # the test sets it before constructing the driver

    @classmethod
    def GetInstance(cls):
        return cls

    @classmethod
    def GetCameras(cls) -> _CameraList:
        return cls.cameras

    @classmethod
    def ReleaseInstance(cls):
        pass


def _install_fake_pyspin() -> types.ModuleType:
    fake = types.ModuleType("PySpin")
    for cast in ("CEnumerationPtr", "CEnumEntryPtr", "CFloatPtr", "CBooleanPtr", "CIntegerPtr", "CCommandPtr"):
        setattr(fake, cast, lambda node: node)
    fake.IsReadable = lambda node: getattr(node, "readable", False)
    fake.IsWritable = lambda node: getattr(node, "writable", False)
    fake.IsImplemented = fake.IsReadable
    fake.SpinnakerException = type("SpinnakerException", (Exception,), {})
    fake.ImageEventHandler = type("ImageEventHandler", (), {"__init__": lambda self, *a, **k: None})
    fake.ImageProcessor = type("ImageProcessor", (), {"SetColorProcessing": lambda self, *a: None})
    for i, name in enumerate(("Mono8", "Mono12", "Mono16", "RGB8", "RGB16", "BayerRG8", "BayerRG12")):
        setattr(fake, f"PixelFormat_{name}", i)
    fake.SPINNAKER_COLOR_PROCESSING_ALGORITHM_HQ_LINEAR = 0
    for i, name in enumerate(("Category", "Integer", "Boolean", "Command", "Float", "String", "Enumeration")):
        setattr(fake, f"intfI{name}", 10 + i)
    fake.System = _System
    sys.modules["PySpin"] = fake
    return fake


PySpin = _install_fake_pyspin()

import control.camera_flir as camera_flir  # noqa: E402  (needs the fake PySpin above)


def _open_flir(monkeypatch, pixel_format: CameraPixelFormat):
    camera = _Camera()
    _System.cameras = _CameraList(camera)
    monkeypatch.setattr(camera_flir, "get_device_info_full", lambda *a, **k: {})
    config = CameraConfig(camera_type=CameraVariant.FLIR, default_pixel_format=pixel_format)
    return camera, camera_flir.FLIRCamera(config, hw_trigger_fn=None, hw_set_strobe_delay_ms_fn=None)


def test_flir_camera_opens_and_reports_mono_from_its_pixel_format(monkeypatch):
    """Regression: __init__ assigned is_color, which AbstractCamera made a read-only property (#530), so no FLIR
    camera could be constructed."""
    _, cam = _open_flir(monkeypatch, CameraPixelFormat.MONO16)
    assert cam.get_pixel_format() == CameraPixelFormat.MONO16
    assert cam.is_color is False


def test_flir_camera_reports_color_from_a_bayer_pixel_format(monkeypatch):
    _, cam = _open_flir(monkeypatch, CameraPixelFormat.BAYER_RG8)
    assert cam.get_pixel_format() == CameraPixelFormat.BAYER_RG8
    assert cam.is_color is True


def test_flir_camera_close_releases_the_camera(monkeypatch):
    camera, cam = _open_flir(monkeypatch, CameraPixelFormat.MONO16)
    cam.close()
    assert camera.deinit_calls == 1
    assert cam.camera is None
    assert cam.is_color is False  # still answerable after close: it derives from the pixel format
