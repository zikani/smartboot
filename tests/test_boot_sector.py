"""Tests for BootSectorManager, LBA MBR generation, bootloader configs, and PE-COFF UEFI validation."""

import os
import struct
import tempfile
import unittest

from core.boot_sector.base import BaseBootSector
from core.boot_sector.manager import BootSectorManager
from core.models import BootSelection, FormatOptions, TargetSystem, USBDevice, WriteJobOptions


class TestBootSector(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_mbr_code_preserves_bios_id(self) -> None:
        mbr = BaseBootSector.build_mbr_boot_code(0x81)
        self.assertEqual(len(mbr), 440)
        self.assertIn(b"\xb2\x81", mbr)

    def test_pe_efi_validation(self) -> None:
        efi_dir = os.path.join(self.tmp.name, "EFI", "BOOT")
        os.makedirs(efi_dir, exist_ok=True)
        efi_path = os.path.join(efi_dir, "BOOTX64.EFI")

        pe = bytearray(256)
        pe[:2] = b"MZ"
        struct.pack_into("<I", pe, 60, 128)
        pe[128:132] = b"PE\x00\x00"
        with open(efi_path, "wb") as f:
            f.write(pe)

        self.assertTrue(BaseBootSector.is_valid_pe_efi(efi_path))
        found = BaseBootSector.find_uefi_bootloader(self.tmp.name)
        self.assertEqual(found, efi_path)

    def test_freedos_syslinux_grub_config_generators(self) -> None:
        BaseBootSector.ensure_freedos_config(self.tmp.name)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, "FDCONFIG.SYS")))
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, "AUTOEXEC.BAT")))

        BaseBootSector.ensure_syslinux_config(self.tmp.name)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, "syslinux.cfg")))

        BaseBootSector.ensure_grub_config(self.tmp.name)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, "boot", "grub", "grub.cfg")))

    def test_non_bootable_skips_bootloader(self) -> None:
        mgr = BootSectorManager(system_override="Linux")
        dev = USBDevice("sdb", "/dev/sdb", "USB", 8 * 1024 ** 3, "8.0 GB")
        opts = WriteJobOptions(
            boot_selection=BootSelection.NON_BOOTABLE,
            format_options=FormatOptions(target_system=TargetSystem.BIOS),
        )
        ok, msg = mgr.write_boot_sector(dev, self.tmp.name, opts)
        self.assertTrue(ok)
        self.assertIn("Non-bootable", msg)


if __name__ == "__main__":
    unittest.main()
