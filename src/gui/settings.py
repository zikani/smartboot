"""Persistent JSON settings store for SmartBoot UI and advanced preferences."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional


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
    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or self._default_path()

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
        if not self.path.is_file():
            return AppSettings()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return AppSettings()
        if not isinstance(raw, dict):
            return AppSettings()
        defaults = asdict(AppSettings())
        filtered = {k: raw[k] for k in defaults if k in raw}
        return AppSettings(**filtered)

    def save(self, settings: AppSettings) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
        except OSError:
            pass
