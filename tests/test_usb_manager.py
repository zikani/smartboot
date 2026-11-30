"""Tests for USBManager device enumeration, filtering, and size warnings."""

import json
import unittest
from unittest.mock import MagicMock, patch

from core.usb_manager import USBManager, format_bytes


class TestUSBManager(unittest.TestCase):
    def test_format_bytes(self) -> None:
        self.assertEqual(format_bytes(0), "0 B")
        self.assertEqual(format_bytes(1024 ** 3), "1.0 GB")

    def test_linux_lsblk_filters_usb_and_hdd(self) -> None:
        lsblk_payload = {
            "blockdevices": [
                {
                    "name": "sda",
                    "path": "/dev/sda",
                    "size": 500107862016,
                    "tran": "sata",
                    "rm": False,
                    "ro": False,
                    "type": "disk",
                    "vendor": "Samsung",
                    "model": "SSD",
                },
                {
                    "name": "sdb",
                    "path": "/dev/sdb",
                    "size": 32000000000,
                    "tran": "usb",
                    "rm": True,
                    "ro": False,
                    "type": "disk",
                    "vendor": "SanDisk",
                    "model": "Ultra",
                    "children": [
                        {
                            "name": "sdb1",
                            "path": "/dev/sdb1",
                            "fstype": "vfat",
                            "mountpoint": "/media/usb",
                            "size": 31990000000,
                        }
                    ],
                },
                {
                    "name": "sdc",
                    "path": "/dev/sdc",
                    "size": 1000204886016,
                    "tran": "usb",
                    "rm": False,
                    "ro": False,
                    "type": "disk",
                    "vendor": "WD",
                    "model": "MyPassport",
                },
            ]
        }
        mock_proc = MagicMock(returncode=0, stdout=json.dumps(lsblk_payload))
        mgr = USBManager(system_override="Linux")

        with patch("core.usb_manager.subprocess.run", return_value=mock_proc):
            removable_only = mgr.get_devices(include_usb_hdd=False)
            self.assertEqual(len(removable_only), 1)
            self.assertEqual(removable_only[0].device_path, "/dev/sdb")
            self.assertEqual(removable_only[0].mount_point, "/media/usb")

            with_hdd = mgr.get_devices(include_usb_hdd=True)
            self.assertEqual(len(with_hdd), 2)
            self.assertEqual([d.name for d in with_hdd], ["sdb", "sdc"])

    def test_empty_returns_empty_list_never_dummy_data(self) -> None:
        mock_proc = MagicMock(returncode=0, stdout=json.dumps({"blockdevices": []}))
        mgr = USBManager(system_override="Linux")
        with patch("core.usb_manager.subprocess.run", return_value=mock_proc), patch(
            "core.usb_manager.os.path.isdir", return_value=False
        ):
            self.assertEqual(mgr.get_devices(), [])


if __name__ == "__main__":
    unittest.main()
