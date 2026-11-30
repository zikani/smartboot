"""Tests for DiskFormatter validation, bad-block scanning, and extended label files."""

import os
import tempfile
import unittest

from core.disk_formatter import DiskFormatter, sanitize_volume_label
from core.models import FileSystemType


class TestDiskFormatter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.fmt = DiskFormatter(system_override="Linux")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_sanitize_volume_label(self) -> None:
        self.assertEqual(
            sanitize_volume_label("Ubuntu 24.04 LTS", FileSystemType.FAT32),
            "UBUNTU 24.0",
        )
        self.assertEqual(
            sanitize_volume_label("bad/name:here*", FileSystemType.NTFS),
            "bad_name_here_",
        )

    def test_bad_block_scan_real_file(self) -> None:
        img = os.path.join(self.tmp.name, "disk.img")
        with open(img, "wb") as f:
            f.write(b"\xAA" * (2 * 1024 * 1024))
        rep = self.fmt.check_bad_blocks(img, passes=2)
        self.assertTrue(rep.passed)
        self.assertEqual(rep.passes_completed, 2)
        self.assertEqual(rep.bad_sectors, 0)
        self.assertEqual(rep.bytes_scanned, 4 * 1024 * 1024)

    def test_extended_label_files(self) -> None:
        DiskFormatter.write_extended_label_files(self.tmp.name, "MYUSB")
        autorun = os.path.join(self.tmp.name, "autorun.inf")
        ico = os.path.join(self.tmp.name, "SmartBoot.ico")
        self.assertTrue(os.path.isfile(autorun))
        self.assertTrue(os.path.isfile(ico))
        with open(autorun, "r", encoding="utf-8") as f:
            txt = f.read()
        self.assertIn("Label=MYUSB", txt)
        with open(ico, "rb") as f:
            self.assertEqual(f.read(4), b"\x00\x00\x01\x00")


if __name__ == "__main__":
    unittest.main()
