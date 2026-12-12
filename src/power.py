"""
Keep the computer awake while a long-running job is in progress.
"""

import ctypes
import logging
import sys
from contextlib import contextmanager

logger = logging.getLogger(__name__)

# SetThreadExecutionState flags (winbase.h)
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
ES_CONTINUOUS = 0x80000000


def _set_execution_state(flags: int) -> int:
    """Call SetThreadExecutionState. Returns the previous state, or 0 on failure."""
    func = ctypes.WinDLL("kernel32").SetThreadExecutionState
    func.argtypes = [ctypes.c_uint32]
    func.restype = ctypes.c_uint32
    return func(flags)


def _try_set_execution_state(flags: int) -> bool:
    """Set the execution state, logging rather than raising on failure."""
    try:
        if _set_execution_state(flags):
            return True
        logger.warning("Windows rejected the stay-awake request (flags=0x%08X)", flags)
    except Exception as e:
        logger.warning("Could not change the Windows stay-awake request: %s", e)
    return False


@contextmanager
def keep_awake():
    """
    Stop Windows from idling into sleep for the duration of the block.

    The display has to stay on too: on Modern Standby (S0 Low Power Idle) machines the
    display turning off starts standby, which suspends desktop apps, and on battery
    Windows drops system-only requests 5 minutes after the sleep timeout.

    The request belongs to the calling thread, so enter and exit on the same thread.
    It cannot prevent user-initiated sleep (closing the lid, pressing the power button).
    Does nothing on other platforms. Never raises if the request fails.
    """
    if sys.platform != "win32":
        yield
        return

    if _try_set_execution_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED):
        logger.info("Keeping the computer and display awake")
    try:
        yield
    finally:
        if _try_set_execution_state(ES_CONTINUOUS):
            logger.info("Released the stay-awake request")
