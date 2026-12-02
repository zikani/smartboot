"""Launch SmartBoot."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from gui.main_window import run


if __name__ == "__main__":
    raise SystemExit(run(ROOT))
