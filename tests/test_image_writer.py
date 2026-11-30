"""Tests for ImageWriter DD mode, verification, Windows To Go SAN policy, and autounattend.xml."""

import os
import tempfile
import unittest
import xml.etree.ElementTree as ET

from core.image_writer import ImageWriter
from core.models import WindowsCustomizeOptions


class TestImageWriter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.writer = ImageWriter()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_dd_write_and_verify(self) -> None:
        src = os.path.join(self.tmp.name, "src.img")
        dst = os.path.join(self.tmp.name, "dst.img")
        payload = os.urandom(512 * 1024)
        with open(src, "wb") as f:
            f.write(payload)
        with open(dst, "wb") as f:
            f.write(b"\x00" * len(payload))

        ok, msg = self.writer.write_dd_image(src, dst, verify=True)
        self.assertTrue(ok, msg)
        with open(dst, "rb") as f:
            self.assertEqual(f.read(), payload)

    def test_verify_written_tree(self) -> None:
        sub = os.path.join(self.tmp.name, "boot")
        os.makedirs(sub, exist_ok=True)
        with open(os.path.join(sub, "vmlinuz"), "wb") as f:
            f.write(b"kernel" * 100)
        count, errs = self.writer.verify_written_tree(self.tmp.name)
        self.assertEqual(count, 1)
        self.assertEqual(errs, 0)

    def test_windows_autounattend_and_wtg_san_policy(self) -> None:
        opts = WindowsCustomizeOptions(
            enabled=True,
            bypass_tpm_ram_secureboot=True,
            bypass_online_account=True,
            disable_data_collection=True,
            disable_bitlocker=True,
            create_local_account=True,
            local_username="SmartUser",
        )
        xml_path = ImageWriter.apply_windows_customization(self.tmp.name, opts)
        self.assertTrue(os.path.isfile(xml_path))
        tree = ET.parse(xml_path)
        root = tree.getroot()
        with open(xml_path, "r", encoding="utf-8") as f:
            xml_text = f.read()
        self.assertIn("BypassTPMCheck", xml_text)
        self.assertIn("BypassNRO", xml_text)
        self.assertIn("PreventDeviceEncryption", xml_text)
        self.assertIn("SmartUser", xml_text)
        self.assertTrue(root.tag.endswith("unattend"))

        san_path = ImageWriter.write_wtg_san_policy(self.tmp.name)
        self.assertTrue(os.path.isfile(san_path))
        with open(san_path, "r", encoding="utf-8") as f:
            self.assertIn("<SanPolicy>4</SanPolicy>", f.read())


if __name__ == "__main__":
    unittest.main()
