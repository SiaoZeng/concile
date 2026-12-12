"""Read process state without consuming anyone's child status or spawning inside a transaction."""

from __future__ import annotations

import sys
from pathlib import Path

from concile.log import get_logger

logger = get_logger(__name__)


def _darwin_zombie(pid: int) -> bool:
    import ctypes as c

    # Darwin sys/proc.h: kinfo_proc starts with extern_proc. Only inspect its stable
    # prefix, and require the PID to match before trusting the platform layout.
    class ProcPrefix(c.Structure):
        _fields_ = [("p_un", c.c_void_p * 2), ("p_vmspace", c.c_void_p), ("p_sigacts", c.c_void_p),
                    ("p_flag", c.c_int), ("p_stat", c.c_byte), ("p_pid", c.c_int)]

    sysctl = c.CDLL(None).sysctl
    mib = (c.c_int * 4)(1, 14, 1, pid)  # CTL_KERN, KERN_PROC, KERN_PROC_PID
    size = c.c_size_t()
    if sysctl(mib, 4, None, c.byref(size), None, 0) or size.value < c.sizeof(ProcPrefix):
        return False
    buf = c.create_string_buffer(size.value)
    if sysctl(mib, 4, buf, c.byref(size), None, 0) or size.value < c.sizeof(ProcPrefix):
        return False
    proc = ProcPrefix.from_buffer(buf)
    return proc.p_pid == pid and proc.p_stat == 5  # SZOMB


def is_zombie(pid: int) -> bool:
    """Only a positive identification overrides a successful signal-zero probe."""
    try:
        if sys.platform == "darwin":
            return _darwin_zombie(pid)
        if sys.platform == "linux":
            # comm can contain spaces and parentheses.
            stat = Path(f"/proc/{pid}/stat").read_bytes()
            return stat.rpartition(b")")[2].split()[:1] == [b"Z"]
    except (AttributeError, ImportError, OSError):
        logger.debug("process state unavailable for pid %d", pid, exc_info=True)
    return False
