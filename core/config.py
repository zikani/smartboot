"""
Persistent user preferences for SmartBoot stored under XDG_CONFIG_HOME/smartboot/settings.json.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass


@dataclass
class AppSettings:
    dark_mode: bool = False
    list_usb_hdd: bool = False
    quick_format: bool = True
    extended_label_icon: bool = True
    verify_after_write: bool = False
    fix_old_bios: bool = False
    use_rufus_mbr: bool = True
    rufus_mbr_bios_id: str = "0x80"
    last_iso_dir: str = ""


class SettingsStore:
    """Loads and saves AppSettings cleanly to disk."""

    def __init__(self, path: str | None = None) -> None:
        self._path = path or self._default_path()

    @staticmethod
    def _default_path() -> str:
        root = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
            os.path.expanduser("~"), ".config"
        )
        cfg_dir = os.path.join(root, "smartboot")
        try:
            os.makedirs(cfg_dir, exist_ok=True)
            return os.path.join(cfg_dir, "settings.json")
        except OSError:
            return os.path.join(tempfile.gettempdir(), "smartboot_settings.json")

    def load(self) -> AppSettings:
        if not os.path.isfile(self._path):
            return AppSettings()
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                return AppSettings()
            defaults = asdict(AppSettings())
            filtered = {k: raw.get(k, v) for k, v in defaults.items()}
            return AppSettings(**filtered)
        except Exception:
            return AppSettings()

    def save(self, settings: AppSettings) -> None:
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            with open(self._path, "w", encoding="utf-8") as f:
                json.dump(asdict(settings), f, indent=2)
        except OSError:
            pass
