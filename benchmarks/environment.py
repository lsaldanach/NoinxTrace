"""Describe the machine and the process without naming the user or the host."""

import ctypes
import os
import platform
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class _ProcessMemory(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_uint32), ("faults", ctypes.c_uint32)] + [
        (name, ctypes.c_size_t)
        for name in (
            "peak_working_set",
            "working_set",
            "peak_paged",
            "paged",
            "peak_nonpaged",
            "nonpaged",
            "pagefile",
            "peak_pagefile",
        )
    ]


class _MemoryStatus(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
        (name, ctypes.c_uint64)
        for name in (
            "total",
            "available",
            "total_page",
            "available_page",
            "total_virtual",
            "available_virtual",
            "extended",
        )
    ]


def memory() -> tuple[int, int]:
    """Current and peak resident bytes of this process (Windows or Linux)."""
    if os.name == "nt":
        kernel = ctypes.windll.kernel32
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        counters = _ProcessMemory()
        counters.cb = ctypes.sizeof(counters)
        read = kernel.K32GetProcessMemoryInfo
        read.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
        if not read(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            raise OSError("cannot read process memory")
        return counters.working_set, counters.peak_working_set
    fields = dict(
        line.split(":", 1)
        for line in Path("/proc/self/status").read_text().splitlines()
    )
    return tuple(int(fields[key].split()[0]) * 1024 for key in ("VmRSS", "VmHWM"))


def total_memory() -> int | None:
    if os.name == "nt":
        status = _MemoryStatus()
        status.length = ctypes.sizeof(status)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        return status.total
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError):
        return None


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    ).stdout.strip()


def capture() -> dict:
    total = total_memory()
    return {
        "os": f"{platform.system()} {platform.version()}",
        "machine": platform.machine(),
        "processor": platform.processor(),
        "logical_cpus": os.cpu_count(),
        "ram_gib": round(total / 1024**3, 1) if total else None,
        "python": platform.python_version(),
        "commit": _git("rev-parse", "--short", "HEAD"),
        # The harness itself is untracked until committed; this flags product edits.
        "product_tree_modified": bool(
            _git("status", "--porcelain", "--", "apps", "packages")
        ),
    }
