"""hidapi's ``hid`` module, imported on first use.

Importing hidapi starts libusb, which scans /dev/bus/usb. The HID laser drivers are imported with
control.microscope on every Squid, simulated or not, so they reach hidapi through this proxy: USB is
touched only once a HID device is actually enumerated or opened. ``hid.enumerate`` / ``hid.device`` and
``monkeypatch.setattr(module.hid, ...)`` behave as with the module itself.
"""

import importlib


class _LazyHid:
    def __getattr__(self, name):
        return getattr(importlib.import_module("hid"), name)


hid = _LazyHid()
