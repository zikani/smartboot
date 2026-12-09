"""Unit tests for SmartBoot backend and PyQt6 GUI features."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

_TEST_QT_APP = None

from bootloader.installer import BootloaderInstaller, build_mbr_boot_code, validate_pe_efi_binary
from gui.settings import AppSettings, SettingsStore
from imaging.compressed import build_vhd_footer, is_compressed_image, open_image_stream
from imaging.device import DeviceError, LinuxDeviceBackend, detect_device_locks, release_device_locks
from imaging.downloader import OFFICIAL_ISO_CATALOG, download_image_file
from imaging.formatter import (
    DiskFormatter,
    FormatCommandError,
    build_minimal_ico,
    darwin_diskutil_command,
    linux_mkfs_command,
    sanitize_volume_label,
    windows_diskpart_script,
    write_extended_label_files,
)
from imaging.iso import ImageKind, compute_checksums, extract_iso_python, probe_image
from imaging.safety import UnsafeTargetError, assert_safe_target_device, makedev
from imaging.writer import (
    DESTRUCTIVE_BAD_BLOCK_TOKEN,
    ImageWriter,
    WindowsCustomizeOptions,
    WriteCancelled,
    WriteRequest,
    _run_cancellable,
    build_autounattend_xml,
    verify_written_tree,
    write_wtg_san_policy,
    zero_mbr_gpt_sectors,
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

    def test_vhd_footer_streaming_and_zst_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zst_path = Path(tmp) / "distro.img.zst"
            zst_path.write_bytes(b"\x28\xB5\x2F\xFD")
            self.assertTrue(is_compressed_image(zst_path))

            raw_iso = Path(tmp) / "disk.iso"
            _make_minimal_iso(raw_iso, label="VHD_ISO")
            raw_bytes = raw_iso.read_bytes()
            footer = build_vhd_footer(len(raw_bytes))
            self.assertEqual(len(footer), 512)
            self.assertEqual(footer[:8], b"conectix")
            self.assertEqual(footer[28:32], b"smbt")
            self.assertEqual(struct.unpack(">I", footer[60:64])[0], 2)

            # Verify one's-complement checksum over 512-byte VHD footer
            stored_cksum = struct.unpack(">I", footer[64:68])[0]
            zeroed = bytearray(footer)
            zeroed[64:68] = b"\x00\x00\x00\x00"
            self.assertEqual(stored_cksum, (~sum(zeroed)) & 0xFFFFFFFF)

            vhd_path = Path(tmp) / "disk.vhd"
            vhd_path.write_bytes(raw_bytes + footer)
            self.assertTrue(is_compressed_image(vhd_path))
            with open_image_stream(vhd_path) as (stream, est_size):
                self.assertEqual(est_size, len(raw_bytes))
                self.assertEqual(stream.read(), raw_bytes)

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

        self.assertEqual(sanitize_volume_label("legacy dos", "FAT"), "LEGACY DOS")
        self.assertEqual(sanitize_volume_label("Enterprise_ReFS_Volume", "ReFS"), "Enterprise_ReFS_Volume")
        fat16_cmd = linux_mkfs_command("/dev/sdb1", "FAT", "MYFAT", cluster_size=4096)
        if fat16_cmd is not None:
            self.assertIn("-F", fat16_cmd)
            self.assertIn("16", fat16_cmd)
        refs_script, _ = windows_diskpart_script(
            disk_num=3,
            device_size=16 * 1024**3,
            scheme="gpt",
            filesystem="ReFS",
            label="WINREFS",
        )
        self.assertIn("fs=refs", refs_script)

    def test_wue_autounattend_wtg_and_verify_tree(self) -> None:
        opts = WindowsCustomizeOptions(
            enabled=True,
            bypass_tpm_ram_secureboot=True,
            bypass_online_account=True,
            disable_data_collection=True,
            disable_bitlocker=True,
            create_local_account=True,
            local_username="LocalAdmin",
            same_region=True,
        )
        xml = build_autounattend_xml(opts)
        self.assertIn("BypassTPMCheck", xml)
        self.assertIn("BypassNRO", xml)
        self.assertIn("PreventDeviceEncryption", xml)
        self.assertIn("LocalAdmin", xml)
        self.assertIn("<ProtectYourPC>3</ProtectYourPC>", xml)
        self.assertIn("Microsoft-Windows-International-Core", xml)
        self.assertIn("<UILanguage>", xml)
        self.assertIn("<UserLocale>", xml)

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
                ("syslinux4", ("boot/syslinux/ldlinux.sys", "boot/syslinux/menu.c32", "boot/syslinux/syslinux.cfg")),
                ("syslinux", ("boot/syslinux/ldlinux.sys", "boot/syslinux/menu.c32", "boot/syslinux/syslinux.cfg")),
                ("grub2", ("boot/grub/grub.cfg", "boot/grub/menu.lst")),
                ("grub4dos", ("grldr", "menu.lst")),
                ("reactos", ("freeldr.sys", "freeldr.ini")),
                ("uefi_shell", ("EFI/BOOT/BOOTX64.EFI", "EFI/BOOT/BOOTAA64.EFI", "startup.nsh")),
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
            self.assertTrue(validate_pe_efi_binary(Path(tmp) / "uefi_shell" / "EFI/BOOT/BOOTX64.EFI"))
            self.assertTrue(validate_pe_efi_binary(Path(tmp) / "uefi_shell" / "EFI/BOOT/BOOTAA64.EFI"))

    def test_system_disk_always_refused(self) -> None:
        writer = ImageWriter(BootloaderInstaller(ROOT))
        cases = (
            ("/dev/sda", [("/dev/sda1", "/")]),
            ("/dev/sda", []),
            (r"\\.\PhysicalDrive0", []),
            ("/dev/disk0", []),
        )
        for sys_dev, proc_mounts in cases:
            req = WriteRequest(
                image=Path(__file__),
                device=UsbDevice(sys_dev, "System", 256 * 1024**3),
                scheme="mbr",
            )
            with (
                mock.patch("imaging.safety._read_proc_mounts", return_value=proc_mounts),
                self.assertRaises(ValueError),
            ):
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
        runtime_ctx = None
        if sys.platform != "win32" and not os.environ.get("XDG_RUNTIME_DIR"):
            runtime_ctx = tempfile.TemporaryDirectory(prefix="sb_xdg_")
            os.chmod(runtime_ctx.name, 0o700)
            os.environ["XDG_RUNTIME_DIR"] = runtime_ctx.name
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
        self.assertEqual(w.start_button.text(), "START")
        self.assertEqual(w.close_button.text(), "CLOSE")
        self.assertEqual(w.scheme_combo.itemText(w.scheme_combo.findData("auto")), "Automatic")
        self.assertEqual(w._log_dialog.windowTitle(), "Log")

        for expected_boot in ("syslinux4", "grub4dos", "reactos", "uefi_shell"):
            self.assertGreaterEqual(w.boot_combo.findData(expected_boot), 0, f"Missing boot_combo {expected_boot}")
        for expected_fs in ("FAT", "ReFS"):
            self.assertGreaterEqual(w.fs_combo.findData(expected_fs), 0, f"Missing fs_combo {expected_fs}")

        w._cheat_force_large_fat32()
        self.assertEqual(w.fs_combo.currentData(), "Large FAT32")
        w._cheat_dual_bios_uefi()
        self.assertEqual(w.target_combo.currentData(), "BIOS or UEFI")
        w._cheat_toggle_bad_blocks()
        self.assertTrue(w.chk_bad_blocks.isChecked())
        self.assertEqual(w.bad_passes_combo.currentData(), 4)
        w._cheat_force_wue()
        self.assertTrue(w._force_wue)
        w._cheat_toggle_zero_wipe()
        self.assertTrue(w._force_zero_wipe)

        from gui.dialogs import DownloadIsoDialog, SettingsDialog, WindowsExperienceDialog

        sd = SettingsDialog(False, False, w)
        self.assertEqual(sd.windowTitle(), "Settings")
        sd.close()
        wue = WindowsExperienceDialog(w)
        self.assertEqual(wue.windowTitle(), "Windows User Experience")
        wue.close()
        dl = DownloadIsoDialog(parent=w)
        self.assertEqual(dl.windowTitle(), "Download ISO Image")
        dl.close()
        w._log_dialog.close()
        w.close()
        app.processEvents()
        w.deleteLater()
        app.processEvents()
        if runtime_ctx is not None:
            os.environ.pop("XDG_RUNTIME_DIR", None)
            runtime_ctx.cleanup()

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

        # Write-read-verify pattern scan on backing file requires explicit destructive confirmation (SB-04)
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
                destructive=True,
                confirmation_token=DESTRUCTIVE_BAD_BLOCK_TOKEN,
            )
            self.assertTrue(any("DESTRUCTIVE write-read-verify" in line for line in logs))
            self.assertEqual(backing.read_bytes(), b"\xFF" * (64 * 1024))

            # Pre-format MBR/GPT zero wipe helper with verification (SB-05)
            backing.write_bytes(b"\xAA" * (2 * 1024 * 1024))
            ok_wipe = zero_mbr_gpt_sectors(UsbDevice(str(backing), "Loop", 2 * 1024 * 1024), logs.append)
            self.assertTrue(ok_wipe)
            wiped = backing.read_bytes()
            self.assertEqual(wiped[:1024], b"\x00" * 1024)
            self.assertEqual(wiped[-4096:], b"\x00" * 4096)

    def test_http_iso_downloader_and_lock_release(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer

        payload = b"SMARTBOOT_HTTP_STREAM_PAYLOAD" * 2048

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args) -> None:
                return

        self.assertGreaterEqual(len(OFFICIAL_ISO_CATALOG), 3)
        srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_port
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "test.iso"
                seen_progress: list[tuple[int, int]] = []
                out = download_image_file(
                    f"http://127.0.0.1:{port}/test.iso",
                    dest,
                    progress_cb=lambda d, tot: seen_progress.append((d, tot)),
                )
                self.assertEqual(out.read_bytes(), payload)
                self.assertGreater(len(seen_progress), 0)
                self.assertEqual(seen_progress[-1], (len(payload), len(payload)))

                with self.assertRaises(ValueError):
                    download_image_file("ftp://example.com/bad.iso", dest)
        finally:
            srv.shutdown()
            srv.server_close()

        rel_count, rel_info = release_device_locks(UsbDevice("/dev/nonexistent_smartboot", "Test", 1024**3), ROOT)
        self.assertEqual(rel_count, 0)
        self.assertIsInstance(rel_info, list)

    def test_res_assets_bundle(self) -> None:
        from resources import load_bytes_resource, load_text_resource, verify_resource_digest

        for subdir in (
            "mbr", "uefi", "syslinux", "grub", "grub2", "freedos",
            "hogger", "icons", "md5", "scripts", "setup",
        ):
            self.assertTrue((ROOT / "res" / subdir).is_dir(), f"Missing res/{subdir}")
        manifest_assets = json.loads((ROOT / "res" / "manifest.json").read_text(encoding="utf-8")).get("assets", {})
        self.assertFalse(any(k.startswith("loc/") for k in manifest_assets), "res/manifest.json must not contain loc/")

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

    def test_sb01_canonical_system_disk_protection(self) -> None:
        writer = ImageWriter(BootloaderInstaller(ROOT))

        # Parameterized Linux OS/boot/EFI fixtures across NVMe, MMC, SATA, virtio, plus symlink & dm mapper
        linux_cases = [
            ("/dev/nvme0n1", [("/dev/nvme0n1p2", "/"), ("/dev/nvme0n1p1", "/boot/efi")], {}),
            ("/dev/nvme0n1p1", [("/dev/nvme0n1p2", "/")], {}),
            ("/dev/mmcblk0", [("/dev/mmcblk0p2", "/"), ("/dev/mmcblk0p1", "/boot")], {}),
            ("/dev/sdb", [("/dev/sdb1", "/"), ("/dev/sda1", "/media/usb")], {}),
            ("/dev/vda", [("/dev/vda2", "/"), ("/dev/vda1", "/efi")], {}),
            ("/dev/disk/by-id/usb-os-root", [("/dev/nvme0n1p2", "/")], {"/dev/disk/by-id/usb-os-root": "/dev/nvme0n1"}),
            ("/dev/mapper/cryptroot", [("/dev/mapper/cryptroot", "/")], {"lsblk": {"/dev/mapper/cryptroot": ["/dev/nvme0n1"]}}),
            ("/dev/mapper/ambig", [("/dev/nvme0n1p1", "/")], {"lsblk": {"/dev/mapper/ambig": ["/dev/sdc", "/dev/sdd"]}}),
        ]
        for candidate, mounts, extra in linux_cases:
            reals = {k: v for k, v in extra.items() if k != "lsblk"}
            lsblk_map = extra.get("lsblk", {})
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("imaging.safety._read_proc_mounts", return_value=mounts),
                mock.patch("imaging.safety._realpath", side_effect=lambda p, m=reals: m.get(p, p)),
                mock.patch("imaging.safety._lsblk_parents", side_effect=lambda p, lm=lsblk_map: lm.get(p, [])),
                mock.patch("subprocess.run") as mock_sub,
                mock.patch("os.open") as mock_open,
            ):
                with self.assertRaises((UnsafeTargetError, ValueError), msg=f"Should refuse {candidate}"):
                    writer.run(
                        WriteRequest(
                            image=Path(__file__),
                            device=UsbDevice(candidate, "Disk", 256 * 1024**3),
                            scheme="mbr",
                        ),
                        lambda _: None,
                        lambda _: None,
                        threading.Event(),
                    )
                with self.assertRaises((UnsafeTargetError, ValueError)):
                    LinuxDeviceBackend(UsbDevice(candidate, "Disk", 256 * 1024**3)).open()
                with self.assertRaises((UnsafeTargetError, ValueError)):
                    DiskFormatter("linux").format_device(
                        UsbDevice(candidate, "Disk", 256 * 1024**3),
                        "mbr",
                        "FAT32",
                        "TEST",
                    )
                mock_sub.assert_not_called()
                mock_open.assert_not_called()

        # Windows non-zero PhysicalDriveN backing OS drive
        with mock.patch("imaging.safety._win32_volume_disk_numbers", return_value=[2]), mock.patch(
            "imaging.safety._powershell_windows_system_disks", return_value=[2]
        ):
            with self.assertRaises(UnsafeTargetError):
                assert_safe_target_device(UsbDevice(r"\\.\PhysicalDrive2", "WinOS", 512 * 1024**3), platform_override="win32")

        # macOS APFS OS disk /dev/disk1 (non-disk0)
        with mock.patch(
            "imaging.safety._diskutil_info_plist",
            return_value={"WholeDisk": True, "ParentWholeDisk": "disk1", "APFSPhysicalStores": [{"APFSPhysicalStore": "disk1s2"}]},
        ):
            with self.assertRaises(UnsafeTargetError):
                assert_safe_target_device(UsbDevice("/dev/disk1", "MacOS", 512 * 1024**3), platform_override="darwin")

        # Mid-run identity change detection
        with mock.patch("imaging.safety._read_proc_mounts", return_value=[("/dev/nvme0n1p1", "/")]):
            initial = assert_safe_target_device(UsbDevice("/dev/sdb", "USB", 8 * 1024**3), platform_override="linux")
            with mock.patch("imaging.safety._realpath", return_value="/dev/sdc"):
                with self.assertRaises(UnsafeTargetError):
                    assert_safe_target_device(
                        UsbDevice("/dev/sdb", "USB", 8 * 1024**3),
                        expected_identity=initial,
                        platform_override="linux",
                    )

    def test_sb02_linux_open_order_and_wipefs_failure(self) -> None:
        from types import SimpleNamespace

        dev = UsbDevice("/dev/sdb", "Removable USB", 8 * 1024**3)
        fake_sdb_stat = SimpleNamespace(st_mode=0o060660, st_rdev=makedev(8, 16), st_size=8 * 1024**3)
        fake_nvme_stat = SimpleNamespace(st_mode=0o060660, st_rdev=makedev(259, 0), st_size=256 * 1024**3)

        real_stat = os.stat

        def _fake_stat(path, *args, **kwargs):
            if str(path) == "/dev/sdb":
                return fake_sdb_stat
            if "nvme0n1" in str(path):
                return fake_nvme_stat
            return real_stat(path, *args, **kwargs)

        # 1. PermissionError on open MUST NEVER run wipefs or umount
        with (
            mock.patch("sys.platform", "linux"),
            mock.patch("imaging.safety._read_proc_mounts", return_value=[("/dev/nvme0n1p1", "/")]),
            mock.patch("imaging.safety._stat_path", side_effect=_fake_stat),
            mock.patch("imaging.device.get_mounted_sources_for_disk", return_value=[]),
            mock.patch("os.stat", side_effect=_fake_stat),
            mock.patch("os.open", side_effect=PermissionError("denied")),
            mock.patch("subprocess.run") as mock_sub,
        ):
            with self.assertRaises(DeviceError):
                LinuxDeviceBackend(dev).open()
            destructive_calls = [
                c.args[0]
                for c in mock_sub.call_args_list
                if os.path.basename(c.args[0][0]) != "lsblk"
            ]
            self.assertEqual(destructive_calls, [])

        # 2. Exclusive open precedes wipefs, and wipefs failure closes fd and aborts BEFORE writes
        call_order: list[str] = []

        def _fake_open(path, flags, *args):
            call_order.append(f"open:{flags & getattr(os, 'O_EXCL', 0)}")
            return 77

        def _fake_sub(argv, **kwargs):
            exe = os.path.basename(argv[0])
            if exe == "lsblk":
                return subprocess.CompletedProcess(argv, 1, "", "")
            call_order.append(f"cmd:{exe}")
            return subprocess.CompletedProcess(argv, 1, "", "wipefs IO error")

        with (
            mock.patch("sys.platform", "linux"),
            mock.patch("imaging.safety._read_proc_mounts", return_value=[("/dev/nvme0n1p1", "/")]),
            mock.patch("imaging.safety._stat_path", side_effect=_fake_stat),
            mock.patch("imaging.device.get_mounted_sources_for_disk", return_value=[]),
            mock.patch("os.stat", side_effect=_fake_stat),
            mock.patch("os.fstat", return_value=fake_sdb_stat),
            mock.patch("imaging.device._query_fd_size_bytes", return_value=8 * 1024**3),
            mock.patch("os.open", side_effect=_fake_open),
            mock.patch("os.close") as mock_close,
            mock.patch("shutil.which", side_effect=lambda n: f"/sbin/{n}"),
            mock.patch("subprocess.run", side_effect=_fake_sub),
        ):
            backend = LinuxDeviceBackend(dev)
            with self.assertRaises(DeviceError):
                backend.open()
            self.assertEqual(call_order[0].split(":")[0], "open")
            self.assertIn("cmd:wipefs", call_order)
            self.assertLess(call_order.index(call_order[0]), call_order.index("cmd:wipefs"))
            mock_close.assert_called_with(77)
            self.assertIsNone(backend._fd)

    def test_sb03_checked_formatter_and_partition_map_verify(self) -> None:
        dev = UsbDevice("/dev/sdb", "Removable USB", 8 * 1024**3)
        good_parted_m = (
            "BYT;\n"
            "/dev/sdb:8589934592B:scsi:512:512:msdos:USB Flash:;\n"
            "1:1048576B:8589934591B:8588886016B:fat32::boot;\n"
        )

        # Fail each prerequisite/command independently and verify no subsequent command runs
        fail_stages = [
            "umount",
            "wipefs",
            "dd",
            "mklabel",
            "mkpart",
            "set",
            "partprobe",
            "print",
            "mkfs.vfat",
        ]
        for target_fail in fail_stages:
            executed: list[str] = []

            def _runner(argv, **kwargs):
                line = " ".join(argv)
                executed.append(line)
                if target_fail in argv[0] or f" {target_fail} " in f" {line} ":
                    return subprocess.CompletedProcess(argv, 2, "", f"forced fail at {target_fail}")
                if "print" in argv and "-m" in argv:
                    return subprocess.CompletedProcess(argv, 0, good_parted_m, "")
                return subprocess.CompletedProcess(argv, 0, "", "")

            mounts_list = [("/dev/nvme0n1p1", "/")] + ([("/dev/sdb1", "/mnt/usb")] if target_fail == "umount" else [])
            with (
                mock.patch("sys.platform", "linux"),
                mock.patch("imaging.safety._read_proc_mounts", return_value=mounts_list),
                mock.patch("imaging.formatter.get_mounted_sources_for_disk", return_value=["/dev/sdb1"] if target_fail == "umount" else []),
                mock.patch("os.path.exists", return_value=True),
                mock.patch("shutil.which", side_effect=lambda n: f"/sbin/{n}"),
                mock.patch("subprocess.run", side_effect=_runner),
            ):
                with self.assertRaises(FormatCommandError, msg=f"Stage {target_fail} should abort"):
                    DiskFormatter("linux").format_device(
                        dev,
                        "mbr",
                        "FAT32",
                        "USB",
                        quick_format=False,
                    )
                self.assertEqual(len(executed), len(set(executed)) if target_fail == executed[-1] else len(executed))
                # Ensure failure stopped immediately on matching stage (nothing ran after)
                self.assertTrue(
                    target_fail in executed[-1] or f" {target_fail} " in f" {executed[-1]} ",
                    f"Unexpected extra commands ran after {target_fail}: {executed}",
                )

        # Bad/empty/mismatched partition table must abort BEFORE mkfs runs
        executed_mkfs_check: list[str] = []

        def _bad_table_runner(argv, **kwargs):
            executed_mkfs_check.append(" ".join(argv))
            if "print" in argv and "-m" in argv:
                return subprocess.CompletedProcess(argv, 0, "BYT;\n/dev/sdb:8589934592B:scsi:512:512:gpt:USB:;\n", "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            mock.patch("sys.platform", "linux"),
            mock.patch("imaging.safety._read_proc_mounts", return_value=[("/dev/nvme0n1p1", "/")]),
            mock.patch("imaging.formatter.get_mounted_sources_for_disk", return_value=[]),
            mock.patch("os.path.exists", return_value=True),
            mock.patch("shutil.which", side_effect=lambda n: f"/sbin/{n}"),
            mock.patch("subprocess.run", side_effect=_bad_table_runner),
        ):
            with self.assertRaises(FormatCommandError):
                DiskFormatter("linux").format_device(dev, "mbr", "FAT32", "USB")
            self.assertFalse(any("mkfs" in cmd for cmd in executed_mkfs_check))

        # Missing executable fails cleanly before any destructive command
        with (
            mock.patch("sys.platform", "linux"),
            mock.patch("imaging.safety._read_proc_mounts", return_value=[("/dev/nvme0n1p1", "/")]),
            mock.patch("os.path.exists", return_value=True),
            mock.patch("shutil.which", return_value=None),
            mock.patch("subprocess.run") as mock_sub,
        ):
            with self.assertRaises(RuntimeError):
                DiskFormatter("linux").format_device(dev, "mbr", "FAT32", "USB")
            mock_sub.assert_not_called()

        # Short command timeout aborts immediately
        with (
            mock.patch("sys.platform", "linux"),
            mock.patch("imaging.safety._read_proc_mounts", return_value=[("/dev/nvme0n1p1", "/")]),
            mock.patch("imaging.formatter.get_mounted_sources_for_disk", return_value=[]),
            mock.patch("os.path.exists", return_value=True),
            mock.patch("shutil.which", side_effect=lambda n: f"/sbin/{n}"),
            mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["wipefs"], 1)),
        ):
            with self.assertRaises(FormatCommandError):
                DiskFormatter("linux").format_device(dev, "mbr", "FAT32", "USB")

    def test_sb04_bad_block_scan_safety_and_cancel_offset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backing = Path(tmp) / "usb_backing.img"
            original = b"\x5A" * (1024 * 1024)
            backing.write_bytes(original)
            dev = UsbDevice(str(backing), "Loop", len(original))
            writer = ImageWriter(BootloaderInstaller(ROOT))
            logs: list[str] = []

            # Default scan MUST be read-only and never modify original bytes
            writer._run_bad_block_scan(dev, 1, lambda _: None, logs.append, threading.Event())
            self.assertEqual(backing.read_bytes(), original)
            self.assertTrue(any("non-destructive read-only" in line for line in logs))

            # Destructive write test MUST fail without confirmation token
            with self.assertRaises((UnsafeTargetError, ValueError)):
                writer._run_bad_block_scan(
                    dev,
                    1,
                    lambda _: None,
                    logs.append,
                    threading.Event(),
                    destructive=True,
                    confirmation_token="WRONG",
                )
            self.assertEqual(backing.read_bytes(), original)

            # Cancellation after first 512 KiB chunk reports exact last completed offset
            cancel_ev = threading.Event()

            def _cancel_after_first(pct: int) -> None:
                if pct > 0:
                    cancel_ev.set()

            with self.assertRaises(WriteCancelled) as ctx:
                writer._run_bad_block_scan(dev, 1, _cancel_after_first, logs.append, cancel_ev)
            self.assertEqual(ctx.exception.last_offset, 512 * 1024)
            self.assertIn("524288", str(ctx.exception))

    def test_sb05_zero_mbr_gpt_short_write_and_readback_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backing = Path(tmp) / "wipe_test.img"
            backing.write_bytes(b"\xAA" * (2 * 1024 * 1024))
            dev = UsbDevice(str(backing), "Loop", 2 * 1024 * 1024)
            logs: list[str] = []

            # Short/zero write must fail and emit no success message
            with mock.patch("imaging.writer.os.write", return_value=0):
                self.assertFalse(zero_mbr_gpt_sectors(dev, logs.append))
            self.assertFalse(any("Zeroed and verified" in m for m in logs))

            # Verification read-back mismatch (stale non-zero bytes) must fail
            logs.clear()
            with mock.patch("imaging.writer._read_exact_fd", return_value=b"\xFF" * (1024 * 1024)):
                self.assertFalse(zero_mbr_gpt_sectors(dev, logs.append))
            self.assertFalse(any("Zeroed and verified" in m for m in logs))

    def test_sb06_source_to_target_integrity_and_additional_risks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp) / "test.iso"
            _make_minimal_iso(iso, label="VERIFY_TEST")
            out_dir = Path(tmp) / "mnt"
            manifest: dict[str, str] = {}
            ok, _ = extract_iso_python(iso, out_dir, manifest_out=manifest)
            self.assertTrue(ok)
            count, _ = verify_written_tree(out_dir, expected_hashes=manifest, require_manifest=True)
            self.assertEqual(count, 1)

            # Corrupt 1 byte on destination file -> verification MUST fail against source manifest
            readme = out_dir / "README.TXT"
            corrupted = bytearray(readme.read_bytes())
            corrupted[0] ^= 0x01
            readme.write_bytes(bytes(corrupted))
            with self.assertRaises(ValueError):
                verify_written_tree(out_dir, expected_hashes=manifest, require_manifest=True)

            # Cooperative subprocess cancellation terminates long subprocess promptly
            cancel_ev = threading.Event()
            threading.Timer(0.15, cancel_ev.set).start()
            with self.assertRaises(WriteCancelled):
                _run_cancellable([sys.executable, "-c", "import time; time.sleep(30)"], cancel=cancel_ev, timeout=30)

            # Windows To Go bcdboot non-zero return code fails instead of logging success
            writer = ImageWriter(BootloaderInstaller(ROOT))
            fake_iso = Path(tmp) / "win_dummy.iso"
            _make_minimal_iso(fake_iso, label="WIN11", win=True)
            wtg_logs: list[str] = []

            def _fake_wtg_extract(iso_path, dest_dir, progress, log, cancel, manifest_out=None):
                (dest_dir / "sources").mkdir(parents=True, exist_ok=True)
                (dest_dir / "sources" / "install.wim").write_bytes(b"WIM")

            real_which = shutil.which

            def _fake_which(name):
                if name in ("wimlib-imagex", "bcdboot"):
                    return f"/usr/bin/{name}"
                return real_which(name) if name == os.path.basename(sys.executable) else None

            def _fake_cancellable(cmd, **kwargs):
                exe = os.path.basename(cmd[0])
                if exe == "wimlib-imagex":
                    win_target = Path(cmd[4]) / "Windows"
                    win_target.mkdir(parents=True, exist_ok=True)
                    return subprocess.CompletedProcess(cmd, 0, "applied", "")
                return subprocess.CompletedProcess(cmd, 5, "", "bcdboot failure")

            mnt_stage = Path(tmp) / "wtg_mnt"
            mnt_stage.mkdir()
            with (
                mock.patch.object(writer, "_extract_iso_to_mount", side_effect=_fake_wtg_extract),
                mock.patch("shutil.which", side_effect=_fake_which),
                mock.patch("imaging.writer._run_cancellable", side_effect=_fake_cancellable),
            ):
                with self.assertRaises(RuntimeError):
                    writer._deploy_windows_to_go(fake_iso, mnt_stage, lambda _: None, wtg_logs.append, threading.Event())
            self.assertFalse(any("Configured Windows To Go" in l for l in wtg_logs))

        # Busy umount failure reported cleanly in release_device_locks
        with (
            mock.patch("sys.platform", "linux"),
            mock.patch("imaging.device.assert_safe_target_device") as mock_safe,
            mock.patch("os.path.exists", return_value=True),
            mock.patch("imaging.device.get_mounted_sources_for_disk", return_value=["/dev/sdb1"]),
            mock.patch("shutil.which", side_effect=lambda n: f"/bin/{n}" if n == "umount" else None),
            mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(["umount"], 32, "", "target is busy")),
        ):
            mock_safe.return_value = mock.MagicMock(canonical_disk="/dev/sdb", disk_number=None)
            released, details = release_device_locks(UsbDevice("/dev/sdb", "USB", 8 * 1024**3), ROOT)
            self.assertEqual(released, 0)
            self.assertTrue(any("busy" in d.lower() for d in details))


if __name__ == "__main__":
    unittest.main()
