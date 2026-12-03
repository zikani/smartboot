"""Launch SmartBoot."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "src"))

from gui.main_window import run


def _preset_from_argv() -> dict:
    """Parse the arguments used by the self-elevation relaunch."""
    preset: dict[str, object] = {}
    args = sys.argv[1:]
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--autostart":
            preset["autostart"] = True
        elif arg in {"--image", "--device", "--scheme"} and index + 1 < len(args):
            preset[arg[2:]] = args[index + 1]
            index += 1
        index += 1
    return preset


if __name__ == "__main__":
    raise SystemExit(run(ROOT, _preset_from_argv()))
