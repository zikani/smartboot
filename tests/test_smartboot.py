"""Unit tests for SmartBoot backend and PyQt6 GUI features."""

from __future__ import annotations

import gzip
import os
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

_TEST_QT_APP = None

from bootloader.installer import BootloaderInstaller, build_mbr_boot_code, validate_pe_efi_binary
from gui.settings import AppSettings, SettingsStore
from imaging.compressed import is_compressed_image, open_image_stream
from imaging.formatter import (
    build_minimal_ico,
    darwin_diskutil_command,
    linux_mkfs_command,
    sanitize_volume_label,
    windows_diskpart_script,
    write_extended_label_files,
)
from imaging.iso import ImageKind, compute_checksums, extract_iso_python, probe_image
from imaging.writer import (
    ImageWriter,
    WindowsCustomizeOptions,
    WriteRequest,
    build_autounattend_xml,
    verify_written_tree,
    write_wtg_san_policy,
)
from usb.devices import UsbDevice


def _make_minimal_iso(path: Path, label: str = "SMARTBOOT_ISO", win: bool = False, ubuntu: bool = False) -> None:
    """Construct a valid minimal ISO9660 image with a PVD, root dir, and 1 file."""
    sector = 2048
    buf = bytearray(25 * sector)

    # Sector 16: Primary Volume Descriptor
    pvd = 16 * sector
    buf[pvd] = 1
    buf[pvd + 1 : pvd + 6] = b"CD001"
    buf[pvd + 6] = 1
    buf[pvd + 40 : pvd + 72] = label.encode("ascii").ljust(32, b" ")[:32]
    struct.pack_into("<I", buf, pvd + 158, 18)
    struct.pack_into("<I", buf, pvd + 166, sector)

    # Sector 17: Volume Descriptor Set Terminator
    buf[17 * sector] = 255
    buf[17 * sector + 1 : 17 * sector + 6] = b"CD001"

    # Sector 18: Root directory containing README.TXT at LBA 19
    file_data = b"SmartBoot test payload\n"
    if win:
        file_data += b"BOOTMGR SOURCES/BOOT.WIM "
    if ubuntu:
        file_data += b"/casper/vmlinuz "
    buf[19 * sector : 19 * sector + len(file_data)] = file_data

    rd = 18 * sector
    name_bytes = b"README.TXT;1"
    rec_len = 33 + len(name_bytes) + (len(name_bytes) % 2 == 0)
    buf[rd] = rec_len
    struct.pack_into("<I", buf, rd + 2, 19)
    struct.pack_into("<I", buf, rd + 10, len(file_data))
    buf[rd + 25] = 0x00
    buf[rd + 32] = len(name_bytes)
    buf[rd + 33 : rd + 33 + len(name_bytes)] = name_bytes

    if win:
        buf[20 * sector : 20 * sector + 24] = b"BOOTMGR SOURCES/BOOT.WIM"
    if ubuntu:
        buf[20 * sector : 20 * sector + 16] = b"/casper/vmlinuz "

    path.write_bytes(bytes(buf))


class TestSmartBootFeatures(unittest.TestCase):
    def test_iso_probe_and_python_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp) / "ubuntu-live.iso"
            _make_minimal_iso(iso, label="UBUNTU_24_04", ubuntu=True)
            info = probe_image(iso)
            self.assertEqual(info.kind, ImageKind.ISO9660)
            self.assertEqual(info.volume_label, "UBUNTU_24_04")
            self.assertTrue(info.persistence_capable)
            self.assertEqual(info.persistence_label, "writable")

            out_dir = Path(tmp) / "extracted"
            ok, _ = extract_iso_python(iso, out_dir)
            self.assertTrue(ok)
            self.assertTrue((out_dir / "README.TXT").is_file())
            self.assertIn("SmartBoot test payload", (out_dir / "README.TXT").read_text())

    def test_compressed_gz_probe_and_stream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            raw_iso = Path(tmp) / "disk.iso"
            _make_minimal_iso(raw_iso, label="COMPRESSED_ISO")
            gz_path = Path(tmp) / "disk.iso.gz"
            gz_path.write_bytes(gzip.compress(raw_iso.read_bytes()))

            self.assertTrue(is_compressed_image(gz_path))
            info = probe_image(gz_path)
            self.assertTrue(info.is_compressed)
            self.assertEqual(info.kind, ImageKind.ISO9660)
            self.assertEqual(info.volume_label, "COMPRESSED_ISO")

            with open_image_stream(gz_path) as (stream, _):
                data = stream.read()
                self.assertEqual(data, raw_iso.read_bytes())

    def test_checksums_all_algorithms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sample.img"
            p.write_bytes(b"smartboot-digest-check" * 256)
            res = compute_checksums(p)
            self.assertEqual(len(res.md5), 32)
            self.assertEqual(len(res.sha1), 40)
            self.assertEqual(len(res.sha256), 64)
            self.assertEqual(len(res.sha512), 128)

    def test_formatter_labels_commands_and_ico(self) -> None:
        self.assertEqual(sanitize_volume_label("ubuntu 24.04 lts", "FAT32"), "UBUNTU 24.0")
        self.assertEqual(sanitize_volume_label("Fedora:Workstation", "NTFS"), "Fedora_Workstation")

        ico = build_minimal_ico()
        self.assertEqual(ico[:4], b"\x00\x00\x01\x00")
        with tempfile.TemporaryDirectory() as tmp:
            mnt = Path(tmp)
            write_extended_label_files(mnt, "MYUSB")
            self.assertTrue((mnt / "autorun.inf").is_file())
            self.assertTrue((mnt / "SmartBoot.ico").is_file())

        cmd = linux_mkfs_command("/dev/sdb1", "FAT32", "MYUSB", cluster_size=4096)
        if cmd is not None:
            self.assertIn("-F", cmd)
            self.assertIn("32", cmd)

    def test_wue_autounattend_wtg_and_verify_tree(self) -> None:
        opts = WindowsCustomizeOptions(
            enabled=True,
            bypass_tpm_ram_secureboot=True,
            bypass_online_account=True,
            disable_data_collection=True,
            disable_bitlocker=True,
            create_local_account=True,
            local_username="LocalAdmin",
        )
        xml = build_autounattend_xml(opts)
        self.assertIn("BypassTPMCheck", xml)
        self.assertIn("BypassNRO", xml)
        self.assertIn("PreventDeviceEncryption", xml)
        self.assertIn("LocalAdmin", xml)
        self.assertIn("<ProtectYourPC>3</ProtectYourPC>", xml)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            san = write_wtg_san_policy(root)
            self.assertIn("<SanPolicy>4</SanPolicy>", san.read_text(encoding="utf-8"))
            count, total = verify_written_tree(root)
            self.assertEqual(count, 1)
            self.assertGreater(total, 50)

    def test_bootloader_mbr_and_pe_efi(self) -> None:
        mbr = build_mbr_boot_code(0x82)
        self.assertEqual(len(mbr), 440)
        self.assertIn(b"SMARTBOOT_MBR", mbr)
        self.assertIn(bytes([0xB2, 0x82]), mbr)
        self.assertIn(b"\xB4\x42\xCD\x13", mbr)  # Full INT 13h LBA DAP loop in inline fallback

        from res.uefi.build_uefi_ntfs import _build_pe_efi_binary

        with tempfile.TemporaryDirectory() as tmp:
            efi = Path(tmp) / "bootx64.efi"
            efi.write_bytes(_build_pe_efi_binary("x64"))
            self.assertTrue(validate_pe_efi_binary(efi))
            aa64 = Path(tmp) / "bootaa64.efi"
            aa64.write_bytes(_build_pe_efi_binary("aa64"))
            self.assertTrue(validate_pe_efi_binary(aa64))

            inst = BootloaderInstaller(ROOT)
            for boot_sel, expected_files in (
                ("freedos", ("KERNEL.SYS", "COMMAND.COM", "AUTOEXEC.BAT", "FDCONFIG.SYS")),
                ("msdos", ("IO.SYS", "MSDOS.SYS", "COMMAND.COM", "CONFIG.SYS", "AUTOEXEC.BAT")),
                ("syslinux", ("boot/syslinux/ldlinux.sys", "boot/syslinux/menu.c32", "boot/syslinux/syslinux.cfg")),
                ("grub2", ("boot/grub/grub.cfg", "boot/grub/menu.lst")),
            ):
                sub = Path(tmp) / boot_sel
                sub.mkdir()
                inst.install(
                    UsbDevice("/dev/nonexistent_smartboot", "Test", 8 * 1024**3),
                    sub,
                    boot_sel,
                    "mbr",
                    use_smartboot_mbr=False,
                )
                for rel in expected_files:
                    self.assertTrue((sub / rel).is_file(), f"{boot_sel} missing {rel}")
                    self.assertGreater((sub / rel).stat().st_size, 0)

    def test_system_disk_always_refused(self) -> None:
        writer = ImageWriter(BootloaderInstaller(ROOT))
        for sys_dev in ("/dev/sda", r"\\.\PhysicalDrive0", "/dev/disk0"):
            req = WriteRequest(
                image=Path(__file__),
                device=UsbDevice(sys_dev, "System", 256 * 1024**3),
                scheme="mbr",
            )
            with self.assertRaises(ValueError):
                writer.run(req, lambda _: None, lambda _: None, threading.Event())

    def test_settings_store_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SettingsStore(Path(tmp) / "settings.json")
            s = AppSettings(
                dark_mode=True,
                list_usb_hdd=True,
                verify_after_write=True,
                smartboot_mbr_bios_id="0x81",
            )
            store.save(s)
            loaded = store.load()
            self.assertTrue(loaded.dark_mode)
            self.assertTrue(loaded.list_usb_hdd)
            self.assertTrue(loaded.verify_after_write)
            self.assertEqual(loaded.smartboot_mbr_bios_id, "0x81")

    def test_gui_mainwindow_controls(self) -> None:
        if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.gettempdir())
        from PyQt6.QtWidgets import QApplication
        from gui.main_window import MainWindow

        app = QApplication.instance() or QApplication([sys.argv[0]])
        global _TEST_QT_APP
        _TEST_QT_APP = app
        w = MainWindow(ROOT, auto_scan=False)
        w.show()
        self.assertEqual(w.windowTitle(), "SmartBoot 2.0")
        w.adv_drive_toggle.setChecked(True)
        w.adv_format_toggle.setChecked(True)
        app.processEvents()
        self.assertFalse(w.adv_drive_panel.isHidden())
        self.assertFalse(w.adv_format_panel.isHidden())
        self.assertFalse(w.chk_verify.isHidden())
        w._set_language("Deutsch (de-DE)")
        self.assertEqual(w.start_button.text(), "START")
        self.assertEqual(w.close_button.text(), "SCHLIESSEN")
        self.assertEqual(w.chk_usb_hdd.text(), "USB-Festplatten auflisten")
        self.assertEqual(w.chk_quick_format.text(), "Schnellformatierung")
        self.assertEqual(w.adv_drive_toggle.text(), "▾  Erweiterte Laufwerkseigenschaften ausblenden")
        self.assertEqual(w.adv_format_toggle.text(), "▾  Erweiterte Formatierungsoptionen ausblenden")
        self.assertEqual(w.scheme_combo.itemText(w.scheme_combo.findData("auto")), "Automatisch")
        self.assertEqual(w._log_dialog.windowTitle(), "Protokoll")

        from gui.dialogs import SettingsDialog, WindowsExperienceDialog

        sd = SettingsDialog(False, False, w, loc=w._loc)
        self.assertEqual(sd.windowTitle(), "Einstellungen")
        sd.close()
        wue = WindowsExperienceDialog(w, loc=w._loc)
        self.assertEqual(wue.windowTitle(), "Windows-Benutzererfahrung")
        wue.close()
        w.close()
        app.processEvents()
        w.deleteLater()
        app.processEvents()

    def test_cross_platform_formatter_and_bad_block_scan(self) -> None:
        # Windows diskpart multi-partition + persistence + UEFI:NTFS script
        script, need_helper = windows_diskpart_script(
            disk_num=2,
            device_size=16 * 1024**3,
            scheme="gpt",
            filesystem="NTFS",
            label="WIN11",
            persistent_size_mb=2048,
            uefi_ntfs_helper=True,
        )
        self.assertTrue(need_helper)
        self.assertIn("convert gpt", script)
        self.assertIn('label="UEFI_NTFS"', script)
        self.assertIn("size=2048", script)

        # macOS diskutil multi-partition command
        cmd, has_helper = darwin_diskutil_command(
            device_id="/dev/disk2",
            device_size=16 * 1024**3,
            scheme="gpt",
            filesystem="NTFS",
            label="WIN11",
            persistent_size_mb=1024,
            uefi_ntfs_helper=True,
        )
        self.assertTrue(has_helper)
        self.assertEqual(cmd[:3], ["diskutil", "partitionDisk", "/dev/disk2"])
        self.assertIn("UEFI_NTFS", cmd)

        # Write-read-verify pattern scan on backing file (passes 0x00, 0xFF, 0x55, 0xAA)
        with tempfile.TemporaryDirectory() as tmp:
            backing = Path(tmp) / "usb_backing.img"
            backing.write_bytes(b"\x11" * (64 * 1024))
            writer = ImageWriter(BootloaderInstaller(ROOT))
            logs: list[str] = []
            writer._run_bad_block_scan(
                UsbDevice(str(backing), "Loop", 64 * 1024),
                passes=2,
                progress=lambda _: None,
                log=logs.append,
                cancel=threading.Event(),
            )
            self.assertTrue(any("write-read-verify" in line for line in logs))
            self.assertEqual(backing.read_bytes(), b"\xFF" * (64 * 1024))

    def test_res_assets_bundle_and_localization(self) -> None:
        from imaging.device import detect_device_locks
        from resources import list_locales, load_bytes_resource, load_locale, load_text_resource, verify_resource_digest

        for subdir in (
            "mbr", "uefi", "syslinux", "grub", "grub2", "freedos",
            "hogger", "icons", "loc", "md5", "scripts", "setup",
        ):
            self.assertTrue((ROOT / "res" / subdir).is_dir(), f"Missing res/{subdir}")

        # Real x86 LBA MBR (INT 13h AH=42h -> B4 42 CD 13) & signature
        mbr_bytes = load_bytes_resource("mbr", "mbr.bin", app_root=ROOT)
        self.assertEqual(len(mbr_bytes), 440)
        self.assertIn(b"SMARTBOOT_MBR", mbr_bytes)
        self.assertIn(b"\xB4\x42\xCD\x13", mbr_bytes)

        # Real FAT12 UEFI:NTFS helper image containing BOOTX64.EFI + startup.nsh
        uefi_img = load_bytes_resource("uefi", "uefi-ntfs.img", app_root=ROOT)
        self.assertEqual(len(uefi_img), 1024 * 1024)
        self.assertEqual(uefi_img[510:512], b"\x55\xAA")
        self.assertIn(b"UEFI_NTFS", uefi_img[:512])
        self.assertIn(b"BOOTX64 EFI", uefi_img)

        self.assertIn("<svg", load_text_resource("icons", "smartboot.svg", app_root=ROOT))
        self.assertTrue(load_bytes_resource("icons", "smartboot.ico", app_root=ROOT).startswith(b"\x00\x00\x01\x00"))
        self.assertIn("Syslinux", load_text_resource("syslinux", "syslinux.cfg", app_root=ROOT))
        self.assertIn("GRUB", load_text_resource("grub2", "grub.cfg", app_root=ROOT))
        self.assertIn("/Product Server", load_text_resource("setup", "in_place_bypass.cmd", app_root=ROOT))

        # Packed resource bundle fallback & SHA-256 verification
        with tempfile.TemporaryDirectory() as tmp:
            import shutil

            fake_root = Path(tmp)
            packed_res = ROOT / "res" / "smartboot.res"
            packed_manifest = ROOT / "res" / "manifest.json"
            self.assertTrue(packed_res.is_file())
            self.assertTrue(packed_manifest.is_file())

            (fake_root / "res").mkdir()
            shutil.copy2(packed_res, fake_root / "res" / "smartboot.res")
            shutil.copy2(packed_manifest, fake_root / "res" / "manifest.json")

            bundled_mbr = load_bytes_resource("mbr", "mbr.bin", app_root=fake_root)
            self.assertEqual(bundled_mbr, mbr_bytes)
            self.assertTrue(verify_resource_digest("mbr/mbr.bin", bundled_mbr, app_root=fake_root))
            self.assertFalse(verify_resource_digest("mbr/mbr.bin", b"tampered", app_root=fake_root))
            self.assertIn("Français (fr-FR)", list_locales(fake_root))

        # Portable smartboot.ini override precedence
        with tempfile.TemporaryDirectory() as tmp:
            ini_file = Path(tmp) / "smartboot.ini"
            ini_file.write_text("[SmartBoot]\nDarkMode = 1\nBiosId = 0x82\n", encoding="utf-8")
            store = SettingsStore(Path(tmp) / "settings.json", ini_path=ini_file)
            loaded = store.load()
            self.assertTrue(loaded.dark_mode)
            self.assertEqual(loaded.smartboot_mbr_bios_id, "0x82")

        # Device lock detection helper returns cleanly
        locks = detect_device_locks(UsbDevice("/dev/nonexistent_smartboot", "Test", 1024**3), ROOT)
        self.assertIsInstance(locks, list)

        locales = list_locales(ROOT)
        self.assertIn("English (en-US)", locales)
        self.assertIn("Deutsch (de-DE)", locales)
        fr = load_locale("Français (fr-FR)", ROOT)
        self.assertEqual(fr.get("close"), "FERMER")


if __name__ == "__main__":
    unittest.main()
