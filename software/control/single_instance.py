"""Per-user single-instance enforcement for the Squid GUI.

Acquires an exclusive lock file at startup so a second launch by the same
user on the same machine can detect and refuse to run. Backed by Qt's
QLockFile, which embeds the holding process's PID and hostname and reclaims
the lock automatically if the recorded PID is no longer alive (stale-lock
recovery).
"""

import os

# Pin the Qt binding before importing qtpy, matching the convention used by
# every other Qt-using module in this codebase.
os.environ["QT_API"] = "pyqt6"

import getpass
import time
from typing import NamedTuple, Optional

import psutil
from qtpy.QtCore import QDir, QLockFile


class LockAcquireResult(NamedTuple):
    """Result of acquire_single_instance_lock().

    `lock` is the held QLockFile on success, otherwise None. `path` is the
    lock file path, returned in both outcomes so callers can show it in an
    error dialog. `busy` is True when failure was specifically "another
    instance owns the lock" — distinguishing it from permission/path errors,
    which deserve a different message.
    """

    lock: Optional[QLockFile]
    path: str
    busy: bool


def _default_lock_path() -> str:
    return os.path.join(QDir.tempPath(), f"squid-{getpass.getuser()}.lock")


# A Squid that crashed is gone, but on Linux its image-saving processes (forked, so they share its lock) hold the lock
# until they have finished their current image and ended: how long a new Squid waits for them.
DEAD_HOLDER_WAIT_S = 30.0
RETRY_INTERVAL_S = 0.1


def _holder_is_dead(lock: QLockFile) -> bool:
    """The process recorded in the lock file is no longer running (False when the file cannot be read)."""
    known, pid, _hostname, _appname = lock.getLockInfo()
    return known and pid > 0 and not psutil.pid_exists(pid)


def acquire_single_instance_lock(lock_path: Optional[str] = None, wait_s: float = 0.0) -> LockAcquireResult:
    """Try to acquire the Squid single-instance lock.

    While another instance holds it, try again for up to `wait_s` (an in-app restart: the old instance is on its way
    out), or DEAD_HOLDER_WAIT_S once that instance is dead.

    The caller MUST keep the returned QLockFile alive for the app's lifetime;
    QLockFile releases the lock when its destructor runs.

    `lock_path` is for tests; production code calls this with no arguments.
    """
    if lock_path is None:
        lock_path = _default_lock_path()

    lock = QLockFile(lock_path)
    # 0 disables time-based staleness; rely only on PID liveness, so a slow
    # but alive instance is never reclaimed by a wall-clock heuristic.
    lock.setStaleLockTime(0)

    begin = time.monotonic()
    while not lock.tryLock(0):
        if lock.error() != QLockFile.LockFailedError:
            return LockAcquireResult(lock=None, path=lock_path, busy=False)
        waited_s = time.monotonic() - begin
        if waited_s >= wait_s and not (waited_s < DEAD_HOLDER_WAIT_S and _holder_is_dead(lock)):
            return LockAcquireResult(lock=None, path=lock_path, busy=True)
        time.sleep(RETRY_INTERVAL_S)
    return LockAcquireResult(lock=lock, path=lock_path, busy=False)
