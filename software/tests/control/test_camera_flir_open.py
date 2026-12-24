"""The FLIR driver can be opened and closed through its real constructor, and reports colour from its pixel format.

No camera and no Spinnaker SDK: tests/control/flir_test_utils.py installs the fake ``PySpin`` module before the
driver is imported. The nodemap here is a lenient one, just enough for __init__ / _open_camera / close(): every node
answers with a plausible value and accepts writes.
"""

from typing import Dict

import tests.control.flir_test_utils as ft  # first: it installs the fake PySpin that the driver imports
import control.camera_flir as camera_flir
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


def _open_flir(monkeypatch, pixel_format: CameraPixelFormat):
    camera = ft.FakeCamera(_Nodemap())
    ft.connect(monkeypatch, camera)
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
