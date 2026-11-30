"""Tests for SettingsStore persistence."""

import os
import tempfile
import unittest

from core.config import AppSettings, SettingsStore


class TestConfig(unittest.TestCase):
    def test_settings_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "settings.json")
            store = SettingsStore(path=cfg_path)
            s = AppSettings(
                dark_mode=True,
                list_usb_hdd=True,
                quick_format=False,
                verify_after_write=True,
                fix_old_bios=True,
                use_rufus_mbr=False,
                rufus_mbr_bios_id="0x81",
                last_iso_dir="/tmp",
            )
            store.save(s)
            loaded = store.load()
            self.assertEqual(loaded, s)


if __name__ == "__main__":
    unittest.main()
