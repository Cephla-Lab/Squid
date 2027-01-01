"""Will Windows Update restart this computer during a long run?

Only reads the registry, so it needs no administrator rights. On other systems there is nothing to report.
"""

import sys
from datetime import datetime, timedelta, timezone
from typing import List, Optional

_CURRENT_VERSION = r"SOFTWARE\Microsoft\Windows\CurrentVersion"
_PENDING_RESTART_KEYS = (
    _CURRENT_VERSION + r"\WindowsUpdate\Auto Update\RebootRequired",
    _CURRENT_VERSION + r"\Component Based Servicing\RebootPending",
)
_UX_SETTINGS_KEY = r"SOFTWARE\Microsoft\WindowsUpdate\UX\Settings"
_AU_POLICY_KEY = r"SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU"


def _open_key(path: str):
    import winreg

    return winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY)


def _key_exists(path: str) -> bool:
    try:
        with _open_key(path):
            return True
    except OSError:
        return False


def _read_value(path: str, name: str):
    """The value of HKLM\\path\\name, or None if it cannot be read."""
    import winreg

    try:
        with _open_key(path) as key:
            return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


def _paused_until() -> Optional[datetime]:
    text = _read_value(_UX_SETTINGS_KEY, "PauseUpdatesExpiryTime")
    try:
        until = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return until if until.tzinfo else until.replace(tzinfo=timezone.utc)


def _installs_by_itself() -> bool:
    """False if Group Policy turns automatic updates off, or makes Windows ask before installing."""
    return _read_value(_AU_POLICY_KEY, "NoAutoUpdate") != 1 and _read_value(_AU_POLICY_KEY, "AUOptions") not in (2, 3)


def restart_risks(days: int = 14, now: Optional[datetime] = None) -> List[str]:
    """Reasons Windows may restart this computer within `days`, as sentences for the user. Empty if none."""
    if sys.platform != "win32":
        return []
    now = now or datetime.now(timezone.utc)
    risks = []
    if any(_key_exists(path) for path in _PENDING_RESTART_KEYS):
        risks.append("Windows is waiting to restart to finish installing an update.")
    if _installs_by_itself():
        until = _paused_until()
        if until is None or until <= now:
            risks.append("Windows updates are not paused, so an update may install and restart the computer.")
        elif until < now + timedelta(days=days):
            risks.append(f"The pause on Windows updates ends on {until.astimezone():%B %d, %Y at %H:%M}.")
    return risks
