"""Persistent settings store supporting both JSON config and portable INI (res/setup/smartboot.ini)."""

from __future__ import annotations

import configparser
import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional

from resources import load_text_resource


@dataclass
class AppSettings:
    dark_mode: bool = False
    expand_advanced: bool = False
    list_usb_hdd: bool = False
    quick_format: bool = True
    extended_label_icon: bool = True
    verify_after_write: bool = False
    fix_old_bios: bool = False
    use_smartboot_mbr: bool = True
    smartboot_mbr_bios_id: str = "0x80"
    language: str = "English (en-US)"
    last_iso_dir: str = ""
    recent_images: List[str] = field(default_factory=list)


class SettingsStore:
    def __init__(self, path: Optional[Path] = None, ini_path: Optional[Path] = None) -> None:
        self.path = path or self._default_path()
        self.ini_path = ini_path or (Path.cwd() / "smartboot.ini")

    @staticmethod
    def _default_path() -> Path:
        cfg_root = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
        cfg_dir = Path(cfg_root) / "smartboot"
        try:
            cfg_dir.mkdir(parents=True, exist_ok=True)
            return cfg_dir / "settings.json"
        except OSError:
            return Path(tempfile.gettempdir()) / "smartboot_settings.json"

    def load(self) -> AppSettings:
        settings = AppSettings()

        # Seed defaults from bundled res/setup/smartboot.ini if present
        default_ini = load_text_resource("setup", "smartboot.ini")
        if default_ini:
            self._apply_ini_text(settings, default_ini)

        if self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    defaults = asdict(settings)
                    for k in defaults:
                        if k in raw:
                            setattr(settings, k, raw[k])
            except (OSError, json.JSONDecodeError):
                pass

        # Portable smartboot.ini in working directory overrides JSON settings
        if self.ini_path.is_file():
            try:
                self._apply_ini_text(settings, self.ini_path.read_text(encoding="utf-8"))
            except OSError:
                pass
        return settings

    @staticmethod
    def _apply_ini_text(settings: AppSettings, ini_text: str) -> None:
        cp = configparser.ConfigParser()
        try:
            cp.read_string(ini_text)
        except configparser.Error:
            return
        if not cp.has_section("SmartBoot"):
            return
        sec = cp["SmartBoot"]
        bool_map = {
            "DarkMode": "dark_mode",
            "ShowAdvancedDriveProperties": "expand_advanced",
            "QuickFormat": "quick_format",
            "ExtendedLabelIcon": "extended_label_icon",
            "VerifyAfterWrite": "verify_after_write",
            "UseSmartBootMBR": "use_smartboot_mbr",
        }
        for ini_key, attr in bool_map.items():
            if ini_key in sec:
                try:
                    setattr(settings, attr, sec.getboolean(ini_key))
                except ValueError:
                    pass
        if "BiosId" in sec:
            settings.smartboot_mbr_bios_id = sec["BiosId"].strip()

    def save(self, settings: AppSettings) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
        except OSError:
            pass
