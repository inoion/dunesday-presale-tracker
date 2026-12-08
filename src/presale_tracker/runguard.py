"""Guards for long unattended runs.

* `single_run`: only one tracker process talks to the cinema sites at a time.
  Two runs would each keep their own 3 s per-site gap, doubling the request
  rate. The lock is an OS file lock, so it is released if the process dies.
* `keep_awake`: stop Windows idle sleep while a run is going (no-op elsewhere).
"""
from __future__ import annotations

import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path


class RunLocked(RuntimeError):
    pass


def lock_path() -> Path:
    return Path(os.getenv("PRESALE_LOCK_FILE") or Path(tempfile.gettempdir()) / "presale-tracker.lock")


@contextmanager
def single_run():
    p = lock_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    f = open(p, "a+")
    try:
        try:
            if sys.platform == "win32":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RunLocked(f"another presale-tracker run is in progress (lock: {p})") from None
        try:
            yield
        finally:
            if sys.platform == "win32":
                import msvcrt
                f.seek(0)
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
    finally:
        f.close()


@contextmanager
def keep_awake():
    if sys.platform != "win32":
        yield
        return
    import ctypes
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    set_state = ctypes.windll.kernel32.SetThreadExecutionState
    set_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    try:
        yield
    finally:
        set_state(ES_CONTINUOUS)
