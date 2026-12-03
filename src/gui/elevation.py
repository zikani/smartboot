"""Self-elevation helpers for Windows.

SmartBoot can browse images and list USB drives without admin rights. When a
write is requested, the app relaunches itself through ``ShellExecuteW`` with
the ``runas`` verb — Windows shows the UAC prompt and the elevated instance
inherits the pending job through command-line arguments.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def is_elevated() -> bool:
    from imaging.device import is_admin

    return is_admin()


def relaunch_elevated(extra_args: list[str]) -> bool:
    """Start an elevated copy of this application. Returns True on success."""
    if getattr(sys, "frozen", False):
        exe = sys.executable
        argv = [exe, *extra_args]
    else:
        exe = sys.executable
        argv = [exe, str(Path(sys.argv[0]).resolve()), *extra_args]
    params = subprocess.list2cmdline(argv[1:])
    try:
        import ctypes

        result = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", exe, params, str(Path.cwd()), 1
        )
    except Exception:
        return False
    return result > 32
