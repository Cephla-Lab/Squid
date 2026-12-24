"""Refuse to open real hardware where none may be opened.

A simulated microscope, and the test suite, must never reach a real device. On a rig PC a second process
on a serial port garbles the replies the running Squid gets, and whatever it sends goes to the live device.
(A "simulated" build from a rig's machine .ini opened the live Prior stage's port twice: once from
main_hcs.py --simulation, once from a test fixture that then ran an acquisition.)

While ``forbid_real_hardware()`` is active anywhere in the process:

- a Python-level open of a device node (serial, USB, HID: ``/dev/tty*``, ``/dev/serial/``, ``/dev/bus/usb/``,
  ``/dev/hidraw*``, ``/dev/usb/``, ``/dev/cu.*``) raises :class:`RealHardwareForbidden`. This is an audit
  hook on the ``open`` event, so it covers pyserial on POSIX (which opens ports with ``os.open``) and any
  other ``open()``/``os.open()`` of such a path, symlinks included.
- ``serial.Serial.open`` raises, which covers pyserial on every platform (on Windows it opens the port
  through the Win32 API, which the audit hook does not see).
- ``check_real_hardware_allowed()`` raises. Device code that opens hardware inside a native library
  (camera SDKs, the NL5 DLL) calls it before it connects.

The guard sits at the transport, not at the device classes, so a test that gives a device class a fake
serial port still runs. It does not see opens made inside native code; the test suite adds a stub hidapi
and a per-test scan of the open file descriptors for those (tests/hardware_safety.py).
"""

import contextlib
import os
import re
import sys
import threading
from typing import Iterator, List, Optional

# Device nodes that reach real hardware. Bare /dev/tty (the controlling terminal) and /dev/pts are not here.
_DEVICE_PATH = re.compile(r"^/dev/(tty.+|cu\..+|serial/.*|bus/usb/.*|hidraw\d*|usb/.*)$")


class RealHardwareForbidden(RuntimeError):
    """Raised when something tries to reach real hardware where only simulated hardware is allowed."""


_lock = threading.Lock()
_reasons: List[str] = []  # one entry per active forbid_real_hardware(), innermost last
_hook_installed = False
_in_hook = threading.local()


def is_device_path(path) -> bool:
    """True if ``path`` names a serial/USB/HID device node, directly or through a symlink."""
    if isinstance(path, int):
        return False
    try:
        p = os.fsdecode(path)
    except TypeError:
        return False
    if _DEVICE_PATH.match(p):
        return True
    if not p.startswith("/dev/") and not os.path.islink(p):
        return False
    return bool(_DEVICE_PATH.match(os.path.realpath(p)))


def real_hardware_forbidden() -> Optional[str]:
    """The reason real hardware is forbidden right now, or None if it is allowed."""
    reasons = _reasons
    return reasons[-1] if reasons else None


def check_real_hardware_allowed(what: str) -> None:
    """Raise RealHardwareForbidden if real hardware is forbidden; call before connecting to ``what``."""
    reason = real_hardware_forbidden()
    if reason is not None:
        raise RealHardwareForbidden(f"Refusing to open real hardware ({what}): {reason}")


def _audit_hook(event: str, args) -> None:
    if event != "open" or not _reasons or not args:
        return
    if getattr(_in_hook, "active", False):  # is_device_path's own filesystem calls
        return
    _in_hook.active = True
    try:
        if is_device_path(args[0]):
            check_real_hardware_allowed(os.fsdecode(args[0]))
    finally:
        _in_hook.active = False


def _guard_pyserial() -> None:
    try:
        import serial
    except ImportError:
        return
    original_open = serial.Serial.open
    if getattr(original_open, "_squid_hardware_guard", False):
        return

    def open(self, *args, **kwargs):
        check_real_hardware_allowed(f"serial port {self.port}")
        return original_open(self, *args, **kwargs)

    open._squid_hardware_guard = True
    serial.Serial.open = open


def _install_hook() -> None:
    global _hook_installed
    with _lock:
        if not _hook_installed:
            # Neither can be undone; both pass everything through while nothing forbids.
            sys.addaudithook(_audit_hook)
            _guard_pyserial()
            _hook_installed = True


def forbid(reason: str) -> None:
    """Forbid real hardware until a matching ``allow()``. Prefer the context manager."""
    _install_hook()
    with _lock:
        _reasons.append(reason)


def allow(reason: str) -> None:
    """Undo one ``forbid(reason)``."""
    with _lock:
        # Remove the innermost matching entry; nesting from different threads need not unwind in order.
        for i in range(len(_reasons) - 1, -1, -1):
            if _reasons[i] == reason:
                del _reasons[i]
                return
    raise ValueError(f"allow({reason!r}) without a matching forbid()")


@contextlib.contextmanager
def forbid_real_hardware(reason: str) -> Iterator[None]:
    """While active (process-wide, re-entrant), opening real hardware raises RealHardwareForbidden."""
    forbid(reason)
    try:
        yield
    finally:
        allow(reason)


@contextlib.contextmanager
def permit_real_hardware() -> Iterator[None]:
    """Lift every active forbid for the duration. Only for code that is explicitly meant to reach hardware."""
    global _reasons
    with _lock:
        saved, _reasons = _reasons, []
    try:
        yield
    finally:
        with _lock:
            _reasons = saved + _reasons
