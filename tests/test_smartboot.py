"""Unit tests for SmartBoot backend and PyQt6 GUI features."""

from __future__ import annotations

import bz2
import gzip
import json
import lzma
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

from bootloader.installer import BootloaderInstaller, BootloaderInstallError, build_mbr_boot_code, validate_pe_efi_binary
from gui.settings import AppSettings, SettingsStore
from imaging.compressed import build_vhd_footer, is_compressed_image, open_image_stream, preflight_stream_size
from imaging.device import DarwinDeviceBackend, DeviceError, LinuxDeviceBackend, WindowsDeviceBackend, detect_device_locks, release_device_locks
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

    @staticmethod
    def _make_valid_pe_efi_bytes(machine: int = 0x8664, total_size: int = 4096) -> bytes:
        buf = bytearray(max(total_size, 0x200))
        buf[0:2] = b"MZ"
        pe_off = 0x80
        struct.pack_into("<I", buf, 0x3C, pe_off)
        buf[pe_off : pe_off + 4] = b"PE\x00\x00"
        struct.pack_into("<HHIIIHH", buf, pe_off + 4, machine, 1, 0, 0, 0, 0x70, 0x202E)
        opt_off = pe_off + 24
        struct.pack_into("<H", buf, opt_off, 0x020B)
        struct.pack_into("<I", buf, opt_off + 16, 0x1000)
        struct.pack_into("<H", buf, opt_off + 68, 10)  # EFI Application
        return bytes(buf)

    def test_bootloader_mbr_and_pe_efi(self) -> None:
        mbr = build_mbr_boot_code(0x82)
        self.assertEqual(len(mbr), 440)
        self.assertIn(b"SMARTBOOT_MBR", mbr)
        self.assertIn(bytes([0xB2, 0x82]), mbr)
        self.assertIn(b"\xB4\x42\xCD\x13", mbr)  # Full INT 13h LBA DAP loop

        with tempfile.TemporaryDirectory() as tmp:
            efi = Path(tmp) / "bootx64.efi"
            efi.write_bytes(self._make_valid_pe_efi_bytes(0x8664))
            self.assertTrue(validate_pe_efi_binary(efi))
            aa64 = Path(tmp) / "bootaa64.efi"
            aa64.write_bytes(self._make_valid_pe_efi_bytes(0xAA64))
            self.assertTrue(validate_pe_efi_binary(aa64))

            inst = BootloaderInstaller(ROOT)
            self.assertFalse(inst.has_verified_uefi_ntfs())

            # SB-11: Missing genuine upstream binaries/tools MUST fail closed (never write demo stubs)
            with mock.patch("shutil.which", return_value=None):
                for boot_sel in (
                    "freedos",
                    "msdos",
                    "syslinux4",
                    "syslinux",
                    "grub2",
                    "grub4dos",
                    "reactos",
                    "uefi_shell",
                ):
                    supported, reason = inst.check_boot_mode_support(boot_sel)
                    if boot_sel in ("freedos", "syslinux4", "syslinux", "grub2", "uefi_shell"):
                        # Note: if host OS doesn't happen to have /usr/share/freedos or edk2-shell, check fails cleanly
                        pass
                    sub = Path(tmp) / f"missing_{boot_sel}"
                    sub.mkdir()
                    with mock.patch.dict(os.environ, {}, clear=False):
                        if boot_sel == "freedos" and Path("/usr/share/freedos").exists():
                            continue
                        if boot_sel == "uefi_shell" and (
                            Path("/usr/share/edk2-shell").exists()
                            or Path("/usr/share/ovmf").exists()
                            or Path("/usr/share/qemu").exists()
                        ):
                            pass
                        with mock.patch("bootloader.installer.BootloaderInstaller._find_uefi_shell_binaries", return_value=None), mock.patch(
                            "bootloader.installer.BootloaderInstaller._find_freedos_binaries", return_value=(None, None)
                        ):
                            with self.assertRaises(BootloaderInstallError, msg=f"{boot_sel} must fail closed when unbundled"):
                                inst.install(
                                    UsbDevice("/dev/nonexistent_smartboot", "Test", 8 * 1024**3),
                                    sub,
                                    boot_sel,
                                    "mbr",
                                    use_smartboot_mbr=False,
                                )

            # Tiny/stub binaries must be rejected even if supplied via env dir
            stub_dos = Path(tmp) / "stub_dos"
            stub_dos.mkdir()
            (stub_dos / "KERNEL.SYS").write_bytes(b"SmartBoot FreeDOS Kernel")
            (stub_dos / "COMMAND.COM").write_bytes(b"SmartBoot FreeDOS Command")
            with mock.patch.dict(os.environ, {"SMARTBOOT_FREEDOS_DIR": str(stub_dos)}):
                with self.assertRaises(BootloaderInstallError):
                    inst.install(
                        UsbDevice("/dev/nonexistent_smartboot", "Test", 8 * 1024**3),
                        Path(tmp) / "out_stub_dos",
                        "freedos",
                        "mbr",
                        use_smartboot_mbr=False,
                    )

            # Genuine size-validated FreeDOS and UEFI Shell binaries succeed cleanly
            real_dos = Path(tmp) / "real_dos"
            real_dos.mkdir()
            (real_dos / "KERNEL.SYS").write_bytes(b"MZ" + b"\x90" * (24 * 1024))
            (real_dos / "COMMAND.COM").write_bytes(b"\xEB\x10" + b"\x90" * (24 * 1024))
            out_fd = Path(tmp) / "out_real_dos"
            out_fd.mkdir()
            with mock.patch.dict(os.environ, {"SMARTBOOT_FREEDOS_DIR": str(real_dos)}):
                inst.install(
                    UsbDevice("/dev/nonexistent_smartboot", "Test", 8 * 1024**3),
                    out_fd,
                    "freedos",
                    "mbr",
                    use_smartboot_mbr=False,
                )
            for rel in ("KERNEL.SYS", "COMMAND.COM", "AUTOEXEC.BAT", "FDCONFIG.SYS"):
                self.assertTrue((out_fd / rel).is_file())

            real_shell = Path(tmp) / "real_shell"
            real_shell.mkdir()
            (real_shell / "BOOTX64.EFI").write_bytes(self._make_valid_pe_efi_bytes(0x8664, 40 * 1024))
            (real_shell / "BOOTAA64.EFI").write_bytes(self._make_valid_pe_efi_bytes(0xAA64, 40 * 1024))
            out_sh = Path(tmp) / "out_shell"
            out_sh.mkdir()
            with mock.patch.dict(os.environ, {"SMARTBOOT_UEFI_SHELL_DIR": str(real_shell)}):
                inst.install(
                    UsbDevice("/dev/nonexistent_smartboot", "Test", 8 * 1024**3),
                    out_sh,
                    "uefi_shell",
                    "gpt",
                    use_smartboot_mbr=False,
                )
            self.assertTrue(validate_pe_efi_binary(out_sh / "EFI/BOOT/BOOTX64.EFI"))
            self.assertTrue(validate_pe_efi_binary(out_sh / "EFI/BOOT/BOOTAA64.EFI"))

            # Syslinux/GRUB non-zero exit codes raise BootloaderInstallError and never log success
            sys_mods = Path(tmp) / "sys_mods"
            sys_mods.mkdir()
            (sys_mods / "menu.c32").write_bytes(b"\x7fELF" + b"\x00" * 8192)
            out_sys = Path(tmp) / "out_sys"
            out_sys.mkdir()
            sys_logs: list[str] = []
            with (
                mock.patch("shutil.which", side_effect=lambda n: "/usr/bin/syslinux" if n == "syslinux" else None),
                mock.patch.dict(os.environ, {"SMARTBOOT_SYSLINUX_DIR": str(sys_mods)}),
                mock.patch("os.path.exists", return_value=True),
                mock.patch("bootloader.installer.BootloaderInstaller._run_tool", return_value=subprocess.CompletedProcess(["syslinux"], 1, "", "vbr err")),
            ):
                with self.assertRaises(BootloaderInstallError):
                    inst.install(
                        UsbDevice("/dev/sdb", "USB", 8 * 1024**3),
                        out_sys,
                        "syslinux",
                        "mbr",
                        use_smartboot_mbr=False,
                        log=sys_logs.append,
                    )
            self.assertFalse(any("Installed and verified Syslinux" in m for m in sys_logs))

            # Unverified UEFI:NTFS helper must be rejected by DiskFormatter
            with self.assertRaises(RuntimeError):
                DiskFormatter("linux").format_device(
                    UsbDevice("/dev/sdb", "USB", 16 * 1024**3),
                    "gpt",
                    "NTFS",
                    "WIN11",
                    uefi_ntfs_helper=True,
                )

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
                # Default download mode MUST reject plain HTTP
                with self.assertRaises(ValueError):
                    download_image_file(f"http://127.0.0.1:{port}/test.iso", dest)

                import hashlib

                expected_digest = hashlib.sha256(payload).hexdigest()
                sha_meta: dict[str, str] = {}
                seen_progress: list[tuple[int, int]] = []
                out = download_image_file(
                    f"http://127.0.0.1:{port}/test.iso",
                    dest,
                    progress_cb=lambda d, tot: seen_progress.append((d, tot)),
                    allow_http=True,
                    expected_sha256=expected_digest,
                    sha256_out=sha_meta,
                )
                self.assertEqual(out.read_bytes(), payload)
                self.assertEqual(sha_meta.get("sha256"), expected_digest)
                self.assertEqual(sha_meta.get("verified"), "true")
                self.assertGreater(len(seen_progress), 0)
                self.assertEqual(seen_progress[-1], (len(payload), len(payload)))

                # Mismatched SHA-256 MUST fail and leave no .part or output file
                bad_dest = Path(tmp) / "bad.iso"
                with self.assertRaises(ValueError):
                    download_image_file(
                        f"http://127.0.0.1:{port}/test.iso",
                        bad_dest,
                        allow_http=True,
                        expected_sha256="0" * 64,
                    )
                self.assertFalse(bad_dest.exists())
                self.assertFalse(bad_dest.with_name(f".{bad_dest.name}.part").exists())

                # HTTPS -> HTTP downgrade redirect MUST be refused unless allow_http=True
                from imaging.downloader import _StrictSchemeRedirectHandler
                import urllib.request

                strict_handler = _StrictSchemeRedirectHandler(allow_http=False)
                fake_req = urllib.request.Request("https://example.com/file.iso")
                with self.assertRaises(ValueError):
                    strict_handler.redirect_request(fake_req, None, 302, "Found", {}, "http://evil.example/file.iso")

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

        # SB-11/SB-14: Stub bootloader payloads must not be bundled in res/ or manifest.json
        for stub_rel in (
            ("uefi", "uefi-ntfs.img"),
            ("freedos", "KERNEL.SYS"),
            ("freedos", "COMMAND.COM"),
            ("syslinux", "ldlinux.sys"),
            ("syslinux", "menu.c32"),
            ("grub2", "boot.img"),
        ):
            self.assertFalse((ROOT / "res").joinpath(*stub_rel).exists(), f"Stub payload {stub_rel} should be removed")
            self.assertNotIn("/".join(stub_rel), manifest_assets)
        self.assertFalse((ROOT / "res" / "loc").exists(), "res/loc should be removed")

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

    def test_sb09_compressed_expanded_size_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            target = tmp_dir / "target_usb.img"
            target_size = 64 * 1024
            sentinel = b"\x3C" * target_size
            target.write_bytes(sentinel)
            dev = UsbDevice(str(target), "Small USB", target_size)
            writer = ImageWriter(BootloaderInstaller(ROOT))

            payload = b"\x00" * (256 * 1024)  # 4x target capacity, compresses down to a few hundred bytes
            cases = [
                ("bomb.img.gz", gzip.compress(payload)),
                ("bomb.img.bz2", bz2.compress(payload)),
                ("bomb.img.xz", lzma.compress(payload)),
            ]
            for name, compressed_bytes in cases:
                self.assertLess(len(compressed_bytes), target_size)
                img_path = tmp_dir / name
                img_path.write_bytes(compressed_bytes)

                info = probe_image(img_path)
                self.assertTrue(info.is_compressed)
                self.assertFalse(info.size_known)
                self.assertEqual(info.size, 0)

                # Preflight check catches expanded stream size > target capacity BEFORE opening/writing device
                with mock.patch("imaging.writer.open_device") as mock_open:
                    with self.assertRaises(ValueError, msg=f"{name} should fail expanded size preflight"):
                        writer.run(
                            WriteRequest(image=img_path, device=dev, scheme="mbr"),
                            lambda _: None,
                            lambda _: None,
                            threading.Event(),
                        )
                    mock_open.assert_not_called()
                self.assertEqual(target.read_bytes(), sentinel)

            # Direct per-chunk capacity guard in _write_raw_dd stops before writing out-of-range bytes
            exact_gz = tmp_dir / "direct_guard.img.gz"
            exact_gz.write_bytes(gzip.compress(b"A" * (96 * 1024)))
            with mock.patch("imaging.writer.CHUNK_SIZE", 32 * 1024):
                with self.assertRaises(ValueError) as ctx:
                    writer._write_raw_dd(
                        WriteRequest(image=exact_gz, device=dev, scheme="mbr"),
                        96 * 1024,
                        lambda _: None,
                        lambda _: None,
                        threading.Event(),
                    )
            self.assertIn("partial_written=", str(ctx.exception))
            self.assertLessEqual(target.stat().st_size, target_size)

            # Mocked zst decompression failure raises RuntimeError cleanly
            zst_path = tmp_dir / "bad.img.zst"
            zst_path.write_bytes(b"\x28\xB5\x2F\xFD")
            fake_proc = mock.MagicMock()
            fake_proc.stdout = mock.MagicMock()
            fake_proc.stdout.read.side_effect = [b"chunk", b""]
            fake_proc.stderr = mock.MagicMock()
            fake_proc.stderr.read.return_value = b"corrupt zstd frame"
            fake_proc.wait.return_value = 1
            fake_proc.poll.return_value = 1
            with (
                mock.patch("shutil.which", return_value="/usr/bin/zstd"),
                mock.patch("subprocess.Popen", return_value=fake_proc),
            ):
                with self.assertRaises(RuntimeError):
                    preflight_stream_size(zst_path, max_bytes=target_size)

    def test_sb10_iso_traversal_cycles_and_bounds(self) -> None:
        from imaging.iso import build_iso_file_manifest

        def _make_custom_iso(
            path: Path,
            entry_name: bytes,
            *,
            entry_lba: int = 19,
            entry_size: int = 12,
            entry_flags: int = 0x00,
            file_bytes: bytes = b"payload-data",
            extra_pvd_root_lba: int = 18,
            total_sectors: int = 22,
            override_rec_len: int | None = None,
            override_name_len: int | None = None,
        ) -> None:
            sector = 2048
            buf = bytearray(total_sectors * sector)
            pvd = 16 * sector
            buf[pvd] = 1
            buf[pvd + 1 : pvd + 6] = b"CD001"
            buf[pvd + 6] = 1
            buf[pvd + 40 : pvd + 72] = b"MAL_ISO".ljust(32, b" ")
            struct.pack_into("<I", buf, pvd + 158, extra_pvd_root_lba)
            struct.pack_into("<I", buf, pvd + 166, sector)
            buf[17 * sector] = 255
            buf[17 * sector + 1 : 17 * sector + 6] = b"CD001"

            rd = 18 * sector
            rec_len = override_rec_len if override_rec_len is not None else (33 + len(entry_name) + (1 if len(entry_name) % 2 == 0 else 0))
            buf[rd] = rec_len
            struct.pack_into("<I", buf, rd + 2, entry_lba)
            struct.pack_into("<I", buf, rd + 10, entry_size)
            buf[rd + 25] = entry_flags
            buf[rd + 32] = override_name_len if override_name_len is not None else len(entry_name)
            buf[rd + 33 : rd + 33 + len(entry_name)] = entry_name

            if entry_flags == 0 and entry_lba * sector + len(file_bytes) <= len(buf):
                buf[entry_lba * sector : entry_lba * sector + len(file_bytes)] = file_bytes
            path.write_bytes(bytes(buf))

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bad_names = [
                b"..\\OUTSIDE.TXT;1",
                b"SUB/../ESC.TXT;1",
                b"/ETC/PASSWD;1",
                b"\\\\SERVER\\SHARE;1",
                b"C:EVIL.TXT;1",
                b"CON;1",
                b"NUL.TXT;1",
                b"A\x00B.TXT;1",
            ]
            for idx, bname in enumerate(bad_names):
                iso_p = base / f"trav_{idx}.iso"
                _make_custom_iso(iso_p, bname)
                out_dir = base / f"out_{idx}"
                ok, msg = extract_iso_python(iso_p, out_dir)
                self.assertFalse(ok, f"Should reject name {bname!r}")
                self.assertIn("rejected", msg.lower())
                self.assertEqual(list(out_dir.rglob("*")), [])
                self.assertFalse((base / "OUTSIDE.TXT").exists())
                with self.assertRaises(ValueError):
                    build_iso_file_manifest(iso_p)

            # Self-referential directory cycle (subdir LBA == root LBA 18)
            cyc_iso = base / "cycle.iso"
            _make_custom_iso(cyc_iso, b"LOOPDIR", entry_lba=18, entry_size=2048, entry_flags=0x02)
            ok_cyc, msg_cyc = extract_iso_python(cyc_iso, base / "out_cyc")
            self.assertFalse(ok_cyc)
            self.assertIn("cycle", msg_cyc.lower())
            with self.assertRaises(ValueError):
                build_iso_file_manifest(cyc_iso)

            # Oversized name_len exceeding record length
            ov_iso = base / "oversized_rec.iso"
            _make_custom_iso(ov_iso, b"FILE.TXT;1", override_rec_len=44, override_name_len=200)
            ok_ov, msg_ov = extract_iso_python(ov_iso, base / "out_ov")
            self.assertFalse(ok_ov)
            self.assertIn("exceeds record length", msg_ov.lower())
            with self.assertRaises(ValueError):
                build_iso_file_manifest(ov_iso)

            # Repeated directory extents (two subdirectories pointing to the same LBA)
            rep_iso = base / "repeated_dir.iso"
            sector = 2048
            rep_buf = bytearray(22 * sector)
            pvd = 16 * sector
            rep_buf[pvd] = 1
            rep_buf[pvd + 1 : pvd + 6] = b"CD001"
            rep_buf[pvd + 6] = 1
            struct.pack_into("<I", rep_buf, pvd + 158, 18)
            struct.pack_into("<I", rep_buf, pvd + 166, sector)
            rep_buf[17 * sector] = 255
            rep_buf[17 * sector + 1 : 17 * sector + 6] = b"CD001"
            off = 18 * sector
            for dname in (b"DIR_A", b"DIR_B"):
                rlen = 33 + len(dname) + (len(dname) % 2 == 0)
                rep_buf[off] = rlen
                struct.pack_into("<I", rep_buf, off + 2, 19)  # Same LBA 19 twice!
                struct.pack_into("<I", rep_buf, off + 10, sector)
                rep_buf[off + 25] = 0x02
                rep_buf[off + 32] = len(dname)
                rep_buf[off + 33 : off + 33 + len(dname)] = dname
                off += rlen
            rep_iso.write_bytes(bytes(rep_buf))
            ok_rep, msg_rep = extract_iso_python(rep_iso, base / "out_rep")
            self.assertFalse(ok_rep)
            self.assertIn("cycle", msg_rep.lower())
            with self.assertRaises(ValueError):
                build_iso_file_manifest(rep_iso)

            # Out-of-bounds / truncated file extent fails closed and leaves no output file
            oob_iso = base / "oob.iso"
            _make_custom_iso(oob_iso, b"TRUNC.BIN;1", entry_lba=21, entry_size=8192, total_sectors=22)
            ok_oob, msg_oob = extract_iso_python(oob_iso, base / "out_oob")
            self.assertFalse(ok_oob)
            self.assertIn("out-of-bounds", msg_oob.lower())
            self.assertFalse((base / "out_oob" / "TRUNC.BIN").exists())
            with self.assertRaises(ValueError):
                build_iso_file_manifest(oob_iso)

            # Verify ImageWriter._extract_iso_to_mount surfaces RuntimeError cleanly when fallback rejects ISO
            writer = ImageWriter(BootloaderInstaller(ROOT))
            with mock.patch("shutil.which", return_value=None):
                with self.assertRaises(RuntimeError):
                    writer._extract_iso_to_mount(
                        base / "trav_0.iso",
                        base / "out_writer",
                        lambda _: None,
                        lambda _: None,
                        threading.Event(),
                    )

    def test_sb12_windows_macos_handle_validation(self) -> None:
        from types import SimpleNamespace

        # 1. Windows handle validation fails closed on unknown identity, mismatched disk number, or size change
        win_dev = UsbDevice(r"\\.\PhysicalDrive2", "WinUSB", 8 * 1024**3)
        fake_k32 = mock.MagicMock()
        fake_k32.CreateFileW.return_value = 999
        with (
            mock.patch("sys.platform", "win32"),
            mock.patch("imaging.safety._win32_volume_disk_numbers", return_value=[0]),
            mock.patch("imaging.safety._powershell_windows_system_disks", return_value=[0]),
            mock.patch("imaging.device._dismount_disk"),
            mock.patch("imaging.device._k32", return_value=fake_k32),
            mock.patch("imaging.device._close_handle") as mock_win_close,
        ):
            # Case A: Cannot prove device number -> fails closed and closes handle
            with mock.patch("imaging.device._win32_query_handle_device_number", return_value=None):
                with self.assertRaises(DeviceError):
                    WindowsDeviceBackend(win_dev).open()
                mock_win_close.assert_called_with(999)

            # Case B: Opened handle resolves to PhysicalDrive3 instead of PhysicalDrive2
            with mock.patch("imaging.device._win32_query_handle_device_number", return_value=3):
                with self.assertRaises(DeviceError):
                    WindowsDeviceBackend(win_dev).open()

            # Case C: Opened handle length changed between guard and open
            with (
                mock.patch("imaging.device._win32_query_handle_device_number", return_value=2),
                mock.patch("imaging.device._win32_query_handle_length", return_value=4 * 1024**3),
            ):
                with self.assertRaises(DeviceError):
                    WindowsDeviceBackend(win_dev).open()

            # Case D: Matching handle identity & size succeeds
            with (
                mock.patch("imaging.device._win32_query_handle_device_number", return_value=2),
                mock.patch("imaging.device._win32_query_handle_length", return_value=8 * 1024**3),
            ):
                wb = WindowsDeviceBackend(win_dev)
                wb.open()
                self.assertEqual(wb.capacity_bytes, 8 * 1024**3)
                wb.close()

        # 2. macOS handle validation checks st_rdev, size, and WholeDisk after unmount
        mac_dev = UsbDevice("/dev/disk2", "MacUSB", 8 * 1024**3)
        st_disk2 = SimpleNamespace(st_mode=0o020660, st_rdev=makedev(14, 2), st_size=0)
        st_disk3 = SimpleNamespace(st_mode=0o020660, st_rdev=makedev(14, 3), st_size=0)
        plist_root = {"WholeDisk": True, "ParentWholeDisk": "disk0"}
        plist_usb = {"WholeDisk": True, "ParentWholeDisk": "disk2", "TotalSize": 8 * 1024**3}

        def _fake_plist(target: str):
            if target == "/dev/disk2":
                return plist_usb
            if target == "/":
                return plist_root
            return None

        with (
            mock.patch("sys.platform", "darwin"),
            mock.patch("imaging.safety._diskutil_info_plist", side_effect=_fake_plist),
            mock.patch("imaging.device._diskutil_info_plist", side_effect=_fake_plist),
            mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(["diskutil"], 0, "", "")),
            mock.patch("os.open", return_value=55),
            mock.patch("os.close") as mock_mac_close,
            mock.patch("os.stat", return_value=st_disk2),
        ):
            # Case A: opened fd rdev changed -> fail closed + close fd
            with (
                mock.patch("os.fstat", return_value=st_disk3),
                mock.patch("imaging.device._query_darwin_fd_size_bytes", return_value=8 * 1024**3),
            ):
                with self.assertRaises(DeviceError):
                    DarwinDeviceBackend(mac_dev).open()
                mock_mac_close.assert_called_with(55)

            # Case B: size mismatch -> fail closed
            with (
                mock.patch("os.fstat", return_value=st_disk2),
                mock.patch("imaging.device._query_darwin_fd_size_bytes", return_value=4 * 1024**3),
            ):
                with self.assertRaises(DeviceError):
                    DarwinDeviceBackend(mac_dev).open()

            # Case C: exact match succeeds
            with (
                mock.patch("os.fstat", return_value=st_disk2),
                mock.patch("imaging.device._query_darwin_fd_size_bytes", return_value=8 * 1024**3),
            ):
                db = DarwinDeviceBackend(mac_dev)
                db.open()
                self.assertEqual(db.capacity_bytes, 8 * 1024**3)
                db.close()

    def test_sb13_gui_close_no_terminate(self) -> None:
        if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        runtime_ctx = None
        if sys.platform != "win32" and not os.environ.get("XDG_RUNTIME_DIR"):
            runtime_ctx = tempfile.TemporaryDirectory(prefix="sb_xdg_close_")
            os.chmod(runtime_ctx.name, 0o700)
            os.environ["XDG_RUNTIME_DIR"] = runtime_ctx.name
        try:
            from PyQt6.QtGui import QCloseEvent
            from PyQt6.QtWidgets import QApplication
            from gui.main_window import MainWindow

            app = QApplication.instance() or QApplication([sys.argv[0]])
            global _TEST_QT_APP
            _TEST_QT_APP = app

            w = MainWindow(ROOT, auto_scan=False)
            fake_thread = mock.MagicMock()
            fake_thread.isRunning.return_value = True
            w._write_thread = fake_thread

            ev = QCloseEvent()
            w.closeEvent(ev)
            self.assertFalse(ev.isAccepted(), "Window close must wait while disk write worker is active")
            self.assertTrue(w._pending_close)
            self.assertTrue(w._cancel.is_set())
            self.assertFalse(w.close_button.isEnabled())
            fake_thread.terminate.assert_not_called()

            # Once worker finishes cooperatively, pending close completes cleanly without terminate()
            fake_thread.isRunning.return_value = False
            w._on_worker_finished()
            app.processEvents()
            fake_thread.terminate.assert_not_called()
            self.assertTrue(w._closing)
            w.deleteLater()
            app.processEvents()
        finally:
            if runtime_ctx is not None:
                os.environ.pop("XDG_RUNTIME_DIR", None)
                runtime_ctx.cleanup()

    def test_sb15_sb16_preview_server_hardening(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime unavailable")

        script = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  isLoopbackHost,
  validateBindConfiguration,
  parseX11LockPid,
  cleanupStaleXLock,
  allocateDisplay,
  isAuthorizedRequest,
} from "./server.mjs";

// SB-15: Loopback default & explicit opt-in + auth for external binds
assert.equal(isLoopbackHost("127.0.0.1"), true);
assert.equal(isLoopbackHost("localhost"), true);
assert.equal(isLoopbackHost("::1"), true);
assert.equal(isLoopbackHost("0.0.0.0"), false);

const defCfg = validateBindConfiguration({ host: "127.0.0.1", allowExternal: false, authToken: "", vncPassword: "" });
assert.equal(defCfg.host, "127.0.0.1");
assert.equal(defCfg.isLoopback, true);

assert.throws(() => validateBindConfiguration({ host: "0.0.0.0", allowExternal: false }), /Refusing/);
assert.throws(
  () => validateBindConfiguration({ host: "0.0.0.0", allowExternal: true, authToken: "short" }),
  /without strong authentication/
);
const extCfg = validateBindConfiguration({
  host: "0.0.0.0",
  allowExternal: true,
  authToken: "super-strong-secret-token",
});
assert.equal(extCfg.isLoopback, false);
assert.equal(isAuthorizedRequest({ headers: {}, url: "/" }, "super-strong-secret-token"), false);
assert.equal(
  isAuthorizedRequest({ headers: { authorization: "Bearer wrong" }, url: "/" }, "super-strong-secret-token"),
  false
);
assert.equal(
  isAuthorizedRequest(
    { headers: { authorization: "Bearer super-strong-secret-token" }, url: "/" },
    "super-strong-secret-token"
  ),
  true
);

// SB-16: Safe PID-checked lock cleanup & dynamic display allocation
assert.equal(parseX11LockPid("      4242\n"), 4242);
assert.equal(parseX11LockPid("not-a-pid\n"), null);

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "sb_x11_test_"));
try {
  fs.mkdirSync(path.join(tmpRoot, ".X11-unix"));
  // Live lock on :99 must NEVER be removed
  fs.writeFileSync(path.join(tmpRoot, ".X99-lock"), "      9999\n");
  fs.writeFileSync(path.join(tmpRoot, ".X11-unix", "X99"), "");
  const liveRes = cleanupStaleXLock(99, { tmpDir: tmpRoot, isAliveFn: (pid) => pid === 9999 });
  assert.equal(liveRes.cleaned, false);
  assert.equal(liveRes.inUse, true);
  assert.equal(fs.existsSync(path.join(tmpRoot, ".X99-lock")), true);
  assert.equal(fs.existsSync(path.join(tmpRoot, ".X11-unix", "X99")), true);

  // Concurrent allocation must skip :99 and choose :100
  const chosen = allocateDisplay({ start: 99, end: 105, tmpDir: tmpRoot, isAliveFn: (pid) => pid === 9999 });
  assert.equal(chosen, ":100");

  // Dead PID lock on :101 MUST be cleaned safely
  fs.writeFileSync(path.join(tmpRoot, ".X101-lock"), "     54321\n");
  fs.writeFileSync(path.join(tmpRoot, ".X11-unix", "X101"), "");
  const deadRes = cleanupStaleXLock(101, { tmpDir: tmpRoot, isAliveFn: () => false });
  assert.equal(deadRes.cleaned, true);
  assert.equal(deadRes.inUse, false);
  assert.equal(fs.existsSync(path.join(tmpRoot, ".X101-lock")), false);

  // Malformed lock on :102 MUST be cleaned safely
  fs.writeFileSync(path.join(tmpRoot, ".X102-lock"), "corrupt-lock");
  const badRes = cleanupStaleXLock(102, { tmpDir: tmpRoot, isAliveFn: () => true });
  assert.equal(badRes.cleaned, true);
  assert.equal(badRes.reason, "malformed-lock");
} finally {
  fs.rmSync(tmpRoot, { recursive: true, force: true });
}
console.log("server_hardening_ok");
"""
        proc = subprocess.run(
            [node, "--input-type=module", "-e", script],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"node hardening check failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("server_hardening_ok", proc.stdout)

    def test_sb17_packaging_hook_and_workflows(self) -> None:
        hook_txt = (ROOT / "packaging" / "hooks" / "hook-usb.py").read_text(encoding="utf-8")
        self.assertIn("usb.devices", hook_txt)
        self.assertIn("excludedimports", hook_txt)
        self.assertIn("usb.core", hook_txt)

        for wf_name in ("ci.yml", "release.yml"):
            wf_txt = (ROOT / ".github" / "workflows" / wf_name).read_text(encoding="utf-8")
            self.assertIn("--additional-hooks-dir packaging/hooks", wf_txt)
            self.assertIn("--exclude-module usb.core", wf_txt)
            self.assertIn("hook-usb\\.py", wf_txt)
            self.assertIn("--smoke-test", wf_txt)

        # Verify local --smoke-test execution succeeds cleanly using src/usb/devices.py
        smoke = subprocess.run(
            [sys.executable, str(ROOT / "main.py"), "--smoke-test"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(smoke.returncode, 0, smoke.stderr)
        self.assertIn("SmartBoot smoke test OK", smoke.stdout)

    def test_rich_usb_metadata_and_confirmation_token(self) -> None:
        from usb.devices import _linux_devices, _windows_devices

        # Linux lsblk metadata parsing
        linux_json = json.dumps(
            {
                "blockdevices": [
                    {
                        "name": "sdb",
                        "path": "/dev/sdb",
                        "size": 16 * 1024**3,
                        "type": "disk",
                        "tran": "usb",
                        "rm": True,
                        "model": "Ultra USB 3.0",
                        "vendor": "SanDisk",
                        "serial": "4C5300012345",
                    }
                ]
            }
        )
        with (
            mock.patch("usb.devices._run", return_value=linux_json),
            mock.patch("imaging.safety.is_system_disk", return_value=False),
        ):
            devs = _linux_devices()
        self.assertEqual(len(devs), 1)
        d = devs[0]
        self.assertEqual(d.vendor, "SanDisk")
        self.assertEqual(d.model, "Ultra USB 3.0")
        self.assertEqual(d.serial, "4C5300012345")
        self.assertEqual(d.bus_type, "usb")
        self.assertTrue(d.removable)
        self.assertEqual(d.confirmation_token(), "sdb")
        self.assertIn("4C5300012345", d.detail_summary())

        # Windows Win32_DiskDrive metadata parsing
        win_json = json.dumps(
            [
                {
                    "DeviceID": r"\\.\PhysicalDrive2",
                    "Model": "Kingston DataTraveler",
                    "Manufacturer": "(Standard disk drives)",
                    "SerialNumber": "WIN-SER-999",
                    "InterfaceType": "USB",
                    "MediaType": "External hard disk media",
                    "Size": 64 * 1024**3,
                }
            ]
        )
        with (
            mock.patch("usb.devices._run", return_value=win_json),
            mock.patch("imaging.safety.is_system_disk", return_value=False),
        ):
            wdevs = _windows_devices(include_usb_hdd=True)
        self.assertEqual(len(wdevs), 1)
        wd = wdevs[0]
        self.assertEqual(wd.serial, "WIN-SER-999")
        self.assertEqual(wd.bus_type, "USB")
        self.assertFalse(wd.removable)
        self.assertEqual(wd.confirmation_token(), "PhysicalDrive2")
        self.assertIn("Fixed / USB HDD", wd.detail_summary())

    def test_destructive_write_confirm_dialog(self) -> None:
        if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        runtime_ctx = None
        if sys.platform != "win32" and not os.environ.get("XDG_RUNTIME_DIR"):
            runtime_ctx = tempfile.TemporaryDirectory(prefix="sb_xdg_confirm_")
            os.chmod(runtime_ctx.name, 0o700)
            os.environ["XDG_RUNTIME_DIR"] = runtime_ctx.name
        try:
            from PyQt6.QtWidgets import QApplication
            from gui.dialogs import DestructiveWriteConfirmDialog

            app = QApplication.instance() or QApplication([sys.argv[0]])
            global _TEST_QT_APP
            _TEST_QT_APP = app

            dev = UsbDevice(
                "/dev/sdb",
                "Ultra USB",
                32 * 1024**3,
                model="Ultra USB",
                vendor="SanDisk",
                serial="SER-42",
                bus_type="usb",
                removable=False,
            )
            dlg = DestructiveWriteConfirmDialog(
                dev,
                source_summary="ubuntu.iso",
                scheme="gpt",
                target_system="UEFI (non CSM)",
                filesystem="FAT32",
                volume_label="UBUNTU",
                write_mode="iso",
                verify_after_write=True,
                bad_block_desc="1 pass(es), Read-only (Safe)",
            )
            self.assertFalse(dlg.ok_button.isEnabled())
            dlg.confirm_edit.setText("sda")
            self.assertFalse(dlg.ok_button.isEnabled())
            dlg.confirm_edit.setText("sdb")
            self.assertTrue(dlg.ok_button.isEnabled())
            dlg.confirm_edit.setText("sdX")
            self.assertFalse(dlg.ok_button.isEnabled())
            dlg.deleteLater()
            app.processEvents()
        finally:
            if runtime_ctx is not None:
                os.environ.pop("XDG_RUNTIME_DIR", None)
                runtime_ctx.cleanup()

    def test_compressed_dd_post_write_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            raw_payload = bytes((i * 37) % 256 for i in range(64 * 1024))
            target = tmp_dir / "target.img"
            target.write_bytes(b"\x00" * len(raw_payload))
            dev = UsbDevice(str(target), "Verify USB", len(raw_payload))
            writer = ImageWriter(BootloaderInstaller(ROOT))

            for ext, data in (
                (".img.gz", gzip.compress(raw_payload)),
                (".img.bz2", bz2.compress(raw_payload)),
                (".img.xz", lzma.compress(raw_payload)),
            ):
                img = tmp_dir / f"ok{ext}"
                img.write_bytes(data)
                logs: list[str] = []
                writer._write_raw_dd(
                    WriteRequest(image=img, device=dev, scheme="mbr", verify_after_write=True),
                    len(raw_payload),
                    lambda _: None,
                    logs.append,
                    threading.Event(),
                )
                self.assertEqual(target.read_bytes(), raw_payload)
                self.assertTrue(any("Compressed DD read-back verification passed" in ln for ln in logs))

            # Simulate silent target corruption during read-back -> MUST fail verification
            from imaging.device import open_device

            gz_img = tmp_dir / "corrupt_check.img.gz"
            gz_img.write_bytes(gzip.compress(raw_payload))
            orig_open = open_device

            class _CorruptingReadBackend:
                def __init__(self, inner):
                    self._inner = inner
                    self.capacity_bytes = inner.capacity_bytes

                def seek(self, off: int) -> None:
                    self._inner.seek(off)

                def write(self, data: bytes) -> None:
                    self._inner.write(data)

                def flush(self) -> None:
                    self._inner.flush()

                def read(self, n: int) -> bytes:
                    chunk = bytearray(self._inner.read(n))
                    if chunk:
                        chunk[0] ^= 0xFF
                    return bytes(chunk)

                def close(self) -> None:
                    self._inner.close()

            with mock.patch("imaging.writer.open_device", side_effect=lambda d, **kw: _CorruptingReadBackend(orig_open(d, **kw))):
                with self.assertRaises(ValueError, msg="Corrupted read-back must raise ValueError"):
                    writer._write_raw_dd(
                        WriteRequest(image=gz_img, device=dev, scheme="mbr", verify_after_write=True),
                        len(raw_payload),
                        lambda _: None,
                        lambda _: None,
                        threading.Event(),
                    )

    def test_os_aware_capability_gating_and_tooltips(self) -> None:
        from imaging.formatter import check_filesystem_support

        # Windows: ReFS/NTFS allowed, ext4 blocked
        self.assertTrue(check_filesystem_support("NTFS", platform_override="win32")[0])
        self.assertTrue(check_filesystem_support("ReFS", platform_override="win32")[0])
        ok_ext4, reason_ext4 = check_filesystem_support("ext4", platform_override="win32")
        self.assertFalse(ok_ext4)
        self.assertIn("Windows", reason_ext4)

        # Linux: ReFS blocked; missing mkfs.ntfs disables NTFS cleanly
        ok_refs, reason_refs = check_filesystem_support("ReFS", platform_override="linux")
        self.assertFalse(ok_refs)
        self.assertIn("ReFS", reason_refs)
        with mock.patch("shutil.which", side_effect=lambda name: f"/sbin/{name}" if name == "mkfs.vfat" else None):
            self.assertTrue(check_filesystem_support("FAT32", platform_override="linux")[0])
            ok_ntfs, reason_ntfs = check_filesystem_support("NTFS", platform_override="linux")
            self.assertFalse(ok_ntfs)
            self.assertIn("ntfs-3g", reason_ntfs)

        # GUI combo gating disables unsupported options & sets tooltips
        if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        runtime_ctx = None
        if sys.platform != "win32" and not os.environ.get("XDG_RUNTIME_DIR"):
            runtime_ctx = tempfile.TemporaryDirectory(prefix="sb_xdg_caps_")
            os.chmod(runtime_ctx.name, 0o700)
            os.environ["XDG_RUNTIME_DIR"] = runtime_ctx.name
        try:
            from PyQt6.QtCore import Qt
            from PyQt6.QtGui import QStandardItemModel
            from PyQt6.QtWidgets import QApplication
            from gui.main_window import MainWindow

            app = QApplication.instance() or QApplication([sys.argv[0]])
            global _TEST_QT_APP
            _TEST_QT_APP = app

            w = MainWindow(ROOT, auto_scan=False)
            refs_idx = w.fs_combo.findData("ReFS")
            w.fs_combo.setCurrentIndex(refs_idx)
            w._refresh_os_capabilities(platform_override="linux")
            model = w.fs_combo.model()
            self.assertIsInstance(model, QStandardItemModel)
            refs_item = model.item(refs_idx)
            self.assertFalse(bool(refs_item.flags() & Qt.ItemFlag.ItemIsEnabled))
            self.assertIn("Windows", refs_item.toolTip())
            self.assertNotEqual(w.fs_combo.currentData(), "ReFS")
            w.deleteLater()
            app.processEvents()
        finally:
            if runtime_ctx is not None:
                os.environ.pop("XDG_RUNTIME_DIR", None)
                runtime_ctx.cleanup()

    def test_uefi_ntfs_provenance_cli_and_report(self) -> None:
        from res.uefi.build_uefi_ntfs import verify_uefi_ntfs_upstream, write_provenance

        installer = BootloaderInstaller(ROOT)
        rep = installer.verify_provenance_report()
        self.assertIn("uefi_ntfs", rep)
        self.assertFalse(rep["uefi_ntfs"]["supported"])

        with tempfile.TemporaryDirectory() as tmp:
            up_dir = Path(tmp) / "upstream"
            fake_img = Path(tmp) / "uefi-ntfs.img"
            # Valid-sized non-stub payload passes provenance generation & verification
            fake_img.write_bytes(b"\x55\xAA" + (b"\x42" * (300 * 1024)))
            prov = write_provenance(
                fake_img,
                upstream_dir=up_dir,
                source_url="https://github.com/pbatard/rufus/raw/master/res/uefi/uefi-ntfs.img",
                version="test-1.0",
                license_name="GPL-2.0-or-later",
            )
            self.assertTrue(prov.is_file())
            ok, msg = verify_uefi_ntfs_upstream(up_dir)
            self.assertTrue(ok, msg)

            # Missing license metadata must fail verification
            manifest = json.loads(prov.read_text(encoding="utf-8"))
            manifest["license"] = ""
            manifest["files"]["uefi-ntfs.img"]["license"] = ""
            prov.write_text(json.dumps(manifest), encoding="utf-8")
            ok_bad_meta, _ = verify_uefi_ntfs_upstream(up_dir)
            self.assertFalse(ok_bad_meta)

            # Tampered image fails SHA-256 verification
            (up_dir / "uefi-ntfs.img").write_bytes(b"\x99" * (300 * 1024))
            ok_tamper, _ = verify_uefi_ntfs_upstream(up_dir)
            self.assertFalse(ok_tamper)

            # Stub marker rejected by write_provenance
            stub = Path(tmp) / "stub.img"
            stub.write_bytes(b"SmartBoot UEFI:NTFS" + (b"\x00" * (300 * 1024)))
            with self.assertRaises(ValueError):
                write_provenance(
                    stub,
                    upstream_dir=up_dir,
                    source_url="https://example.com/uefi-ntfs.img",
                    version="0.0",
                    license_name="MIT",
                )

    def test_qemu_boot_check_script(self) -> None:
        script = ROOT / "scripts" / "qemu_boot_check.py"
        self.assertTrue(script.is_file())
        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp) / "test.iso"
            _make_minimal_iso(iso)
            proc = subprocess.run(
                [sys.executable, str(script), "--image", str(iso), "--mode", "both", "--dry-run"],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("[BIOS]", proc.stdout)
            self.assertIn("[UEFI]", proc.stdout)
            self.assertIn("-snapshot", proc.stdout)
            self.assertIn("readonly=on", proc.stdout)
            self.assertIn("if=pflash", proc.stdout)

        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            import qemu_boot_check as qbc

            ok_pass, _ = qbc.classify_boot_output("GNU GRUB version 2.06")
            self.assertTrue(ok_pass)
            ok_fail, _ = qbc.classify_boot_output("No bootable device.")
            self.assertFalse(ok_fail)
        finally:
            sys.path.pop(0)

    def test_drive_backup_engine_and_cancel(self) -> None:
        import hashlib
        from imaging.backup import backup_device_to_image

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src = tmp_dir / "source_usb.bin"
            payload = (b"SMARTBOOT_BACKUP_BLOCK_" * 10000)[: 2 * 1024 * 1024 + 123]
            src.write_bytes(payload)
            dev = UsbDevice(str(src), "BackupTestUSB", len(payload))

            # Raw .img backup + SHA-256 sidecar
            img_out = tmp_dir / "backup.img"
            res_img = backup_device_to_image(dev, img_out)
            self.assertEqual(img_out.read_bytes(), payload)
            self.assertEqual(res_img.sha256, hashlib.sha256(payload).hexdigest())
            self.assertTrue(res_img.checksum_file and res_img.checksum_file.is_file())
            self.assertIn(res_img.sha256, res_img.checksum_file.read_text(encoding="utf-8"))

            # Compressed .vhd.gz backup decompresses to padded payload + valid VHD footer
            vhd_gz_out = tmp_dir / "backup.vhd.gz"
            res_vhd_gz = backup_device_to_image(dev, vhd_gz_out)
            self.assertTrue(res_vhd_gz.compressed)
            self.assertEqual(res_vhd_gz.sha256, hashlib.sha256(vhd_gz_out.read_bytes()).hexdigest())
            raw_vhd = gzip.decompress(vhd_gz_out.read_bytes())
            self.assertEqual(raw_vhd[: len(payload)], payload)
            self.assertEqual(raw_vhd[-512:-504], b"conectix")

            # Cancellation cleans up temporary .part file
            cancel_dest = tmp_dir / "cancelled.img.gz"
            cancel_ev = threading.Event()
            cancel_ev.set()
            with self.assertRaises(InterruptedError):
                backup_device_to_image(dev, cancel_dest, cancel_check=cancel_ev.is_set)
            self.assertFalse(cancel_dest.exists())
            self.assertFalse(cancel_dest.with_name(f".{cancel_dest.name}.part").exists())

    def test_log_dialog_timestamps_rotation_and_json_export(self) -> None:
        if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        runtime_ctx = None
        if sys.platform != "win32" and not os.environ.get("XDG_RUNTIME_DIR"):
            runtime_ctx = tempfile.TemporaryDirectory(prefix="sb_xdg_log_")
            os.chmod(runtime_ctx.name, 0o700)
            os.environ["XDG_RUNTIME_DIR"] = runtime_ctx.name
        try:
            from PyQt6.QtWidgets import QApplication
            from gui.dialogs import LogDialog

            app = QApplication.instance() or QApplication([sys.argv[0]])
            global _TEST_QT_APP
            _TEST_QT_APP = app

            with tempfile.TemporaryDirectory() as tmp:
                log_file = Path(tmp) / "session.log"
                dlg = LogDialog(log_path=log_file, diagnostics_provider=lambda: {"probe": "ok"})
                dlg.MAX_LOG_BYTES = 40
                dlg.append_line("First diagnostic message for SmartBoot testing")
                dlg.append_line("Second diagnostic message triggering log rotation")
                self.assertTrue(log_file.is_file())
                self.assertTrue(log_file.with_name("session.log.1").is_file())
                self.assertEqual(len(dlg.entries()), 2)
                self.assertRegex(dlg._edit.toPlainText(), r"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]")

                export_path = Path(tmp) / "diag.json"
                dlg.export_json_to(export_path)
                data = json.loads(export_path.read_text(encoding="utf-8"))
                self.assertEqual(data["diagnostics"]["probe"], "ok")
                self.assertEqual(len(data["entries"]), 2)
                dlg.deleteLater()
                app.processEvents()
        finally:
            if runtime_ctx is not None:
                os.environ.pop("XDG_RUNTIME_DIR", None)
                runtime_ctx.cleanup()

    def test_bootloader_status_dialog(self) -> None:
        if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        runtime_ctx = None
        if sys.platform != "win32" and not os.environ.get("XDG_RUNTIME_DIR"):
            runtime_ctx = tempfile.TemporaryDirectory(prefix="sb_xdg_bstat_")
            os.chmod(runtime_ctx.name, 0o700)
            os.environ["XDG_RUNTIME_DIR"] = runtime_ctx.name
        try:
            from PyQt6.QtWidgets import QApplication
            from gui.dialogs import BootloaderStatusDialog

            app = QApplication.instance() or QApplication([sys.argv[0]])
            global _TEST_QT_APP
            _TEST_QT_APP = app

            dlg = BootloaderStatusDialog(BootloaderInstaller(ROOT))
            self.assertEqual(dlg.table.rowCount(), 9)
            labels = [dlg.table.item(i, 0).text() for i in range(dlg.table.rowCount())]
            self.assertIn("UEFI:NTFS", labels)
            self.assertIn("FreeDOS", labels)
            dlg.deleteLater()
            app.processEvents()
        finally:
            if runtime_ctx is not None:
                os.environ.pop("XDG_RUNTIME_DIR", None)
                runtime_ctx.cleanup()

    def test_fetch_upstream_bootloaders_script(self) -> None:
        import re

        script = ROOT / "scripts" / "fetch_upstream_bootloaders.py"
        self.assertTrue(script.is_file())
        proc = subprocess.run(
            [sys.executable, str(script), "--list"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("bootx64_signed.efi", proc.stdout)
        self.assertIn("ntfs_x64.efi", proc.stdout)

        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            import fetch_upstream_bootloaders as fub

            self.assertGreaterEqual(len(fub.PINNED_UEFI_NTFS_ASSETS), 6)
            for asset in fub.PINNED_UEFI_NTFS_ASSETS:
                self.assertTrue(asset.url.startswith("https://"))
                self.assertTrue(re.match(r"^[0-9a-f]{64}$", asset.sha256))
                self.assertTrue(asset.license_spdx)
        finally:
            sys.path.pop(0)

    def test_pki_authenticode_dbx_sbat_audit(self) -> None:
        from security.pki import (
            EFI_CERT_SHA256_GUID,
            audit_efi_binary,
            compute_authenticode_sha256,
            parse_uefi_signature_list_sha256,
        )

        # Build a minimal valid PE32+ EFI binary with a .sbat section
        def _build_efi(sbat_csv: bytes, checksum: int = 0) -> bytes:
            buf = bytearray(0x600)
            buf[0:2] = b"MZ"
            pe_off = 0x80
            struct.pack_into("<I", buf, 0x3C, pe_off)
            buf[pe_off : pe_off + 4] = b"PE\x00\x00"
            struct.pack_into("<HHIIIHH", buf, pe_off + 4, 0x8664, 1, 0, 0, 0, 0xF0, 0x0202)
            opt_off = pe_off + 24
            struct.pack_into("<H", buf, opt_off, 0x020B)       # PE32+
            struct.pack_into("<I", buf, opt_off + 60, 0x200)   # SizeOfHeaders
            struct.pack_into("<I", buf, opt_off + 64, checksum)
            struct.pack_into("<H", buf, opt_off + 68, 10)      # EFI Application
            struct.pack_into("<I", buf, opt_off + 108, 16)     # NumberOfRvaAndSizes
            # Section table (.sbat at offset 0x400)
            sec_off = opt_off + 0xF0
            buf[sec_off : sec_off + 5] = b".sbat"
            struct.pack_into("<II", buf, sec_off + 8, len(sbat_csv), 0x1000)
            struct.pack_into("<II", buf, sec_off + 16, 0x200, 0x400)
            buf[0x400 : 0x400 + len(sbat_csv)] = sbat_csv
            return bytes(buf)

        clean_efi = _build_efi(b"sbat,1,SBAT Version,sbat,1,https://github.com/rhboot/shim\ngrub,4,Free Software,grub,2.12\n", checksum=0x1111)
        same_digest_efi = _build_efi(b"sbat,1,SBAT Version,sbat,1,https://github.com/rhboot/shim\ngrub,4,Free Software,grub,2.12\n", checksum=0x9999)
        d1 = compute_authenticode_sha256(clean_efi)[0]
        d2 = compute_authenticode_sha256(same_digest_efi)[0]
        self.assertEqual(d1, d2, "Authenticode PE digest must exclude CheckSum")

        # Build EFI_SIGNATURE_LIST revoking d1
        owner_guid = b"\x01" * 16
        sig_entry = owner_guid + bytes.fromhex(d1)
        esl = EFI_CERT_SHA256_GUID + struct.pack("<III", 28 + len(sig_entry), 0, len(sig_entry)) + sig_entry
        parsed_dbx = parse_uefi_signature_list_sha256(esl)
        self.assertIn(d1, parsed_dbx)

        with tempfile.TemporaryDirectory() as tmp:
            p_ok = Path(tmp) / "bootx64.efi"
            p_ok.write_bytes(clean_efi)
            rep_ok = audit_efi_binary(p_ok, dbx_hashes=set())
            self.assertTrue(rep_ok.valid_pe)
            self.assertEqual(rep_ok.architecture, "x64")
            self.assertEqual(rep_ok.sbat_status, "ok")
            self.assertFalse(rep_ok.dbx_revoked)

            rep_rev = audit_efi_binary(p_ok, dbx_hashes=parsed_dbx)
            self.assertTrue(rep_rev.dbx_revoked)

            p_old_sbat = Path(tmp) / "old_grub.efi"
            p_old_sbat.write_bytes(_build_efi(b"sbat,1\ngrub,2,FSF,grub,2.06\n"))
            rep_sbat = audit_efi_binary(p_old_sbat, dbx_hashes=set())
            self.assertEqual(rep_sbat.sbat_status, "revoked")

    def test_containers_wim_vhdx_ffu_and_7z(self) -> None:
        import uuid as _uuid
        from imaging.containers import inspect_ffu, inspect_vhdx, inspect_wim, is_7z_archive, pick_primary_7z_member

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 1. Minimal WIM with UTF-16LE XML manifest
            xml_bytes = (
                "<WIM><IMAGE INDEX='1'><NAME>Windows 11 Pro</NAME>"
                "<TOTALBYTES>4294967296</TOTALBYTES>"
                "<WINDOWS><ARCH>9</ARCH><VERSION><MAJOR>10</MAJOR><MINOR>0</MINOR><BUILD>26100</BUILD></VERSION></WINDOWS>"
                "</IMAGE></WIM>"
            ).encode("utf-16-le")
            wim_hdr = bytearray(208)
            wim_hdr[0:8] = b"MSWIM\x00\x00\x00"
            struct.pack_into("<III", wim_hdr, 8, 208, 0x00010D00, 0x00040000)  # LZX
            wim_hdr[24:40] = _uuid.uuid4().bytes_le
            struct.pack_into("<HHI", wim_hdr, 40, 1, 1, 1)
            struct.pack_into("<QQQ", wim_hdr, 72, len(xml_bytes), 208, len(xml_bytes))
            wim_path = tmp_dir / "install.wim"
            wim_path.write_bytes(bytes(wim_hdr) + xml_bytes)
            wim_info = inspect_wim(wim_path)
            self.assertEqual(wim_info.image_count, 1)
            self.assertEqual(wim_info.compression, "LZX")
            self.assertEqual(wim_info.images[0].name, "Windows 11 Pro")
            self.assertEqual(wim_info.images[0].version, "10.0.26100")

            # 2. Minimal VHDX with region & metadata tables
            vhdx_buf = bytearray(0x120000)
            vhdx_buf[0:8] = b"vhdxfile"
            meta_off = 0x100000
            struct.pack_into("<4sIII", vhdx_buf, 0x30000, b"regi", 0, 1, 0)
            meta_guid = _uuid.UUID("8B7CA206-4790-4B9A-B8FE-575F050F886E").bytes_le
            vhdx_buf[0x30010 : 0x30020] = meta_guid
            struct.pack_into("<QII", vhdx_buf, 0x30020, meta_off, 0x10000, 1)
            struct.pack_into("<8sHH", vhdx_buf, meta_off, b"metadata", 0, 2)
            vsize_guid = _uuid.UUID("2FA54224-CD1B-4876-B211-5DBED83BF4B8").bytes_le
            fparam_guid = _uuid.UUID("CAA16737-FA36-4D43-B3B6-33F0AA44E76B").bytes_le
            vhdx_buf[meta_off + 32 : meta_off + 48] = vsize_guid
            struct.pack_into("<III", vhdx_buf, meta_off + 48, 0x1000, 8, 0)
            struct.pack_into("<Q", vhdx_buf, meta_off + 0x1000, 64 * 1024 * 1024)
            vhdx_buf[meta_off + 64 : meta_off + 80] = fparam_guid
            struct.pack_into("<III", vhdx_buf, meta_off + 80, 0x1010, 8, 0)
            struct.pack_into("<II", vhdx_buf, meta_off + 0x1010, 2 * 1024 * 1024, 1)
            vhdx_path = tmp_dir / "disk.vhdx"
            vhdx_path.write_bytes(bytes(vhdx_buf))
            vinfo = inspect_vhdx(vhdx_path)
            self.assertEqual(vinfo.virtual_disk_size, 64 * 1024 * 1024)
            self.assertTrue(vinfo.is_fixed)

            # 3. Minimal FFU security + image header + manifest
            manifest = b"DevicePlatformId=SmartBoot.Test\nSectorSize=512\n"
            sec = struct.pack("<I12sIIII", 32, b"SignedImage ", 128, 0x800C, 0, 0)
            pad = b"\x00" * (128 * 1024 - len(sec))
            img = struct.pack("<I12sII", 24, b"ImageFlash  ", len(manifest), 128 * 1024) + manifest
            ffu_path = tmp_dir / "test.ffu"
            ffu_path.write_bytes(sec + pad + img)
            finfo = inspect_ffu(ffu_path)
            self.assertEqual(finfo.chunk_size_kb, 128)
            self.assertEqual(finfo.platform_id, "SmartBoot.Test")
            self.assertEqual(finfo.sector_size_bytes, 512)

            # 4. 7z magic detection and member chooser
            sz_path = tmp_dir / "os.7z"
            sz_path.write_bytes(b"7z\xbc\xaf\x27\x1c\x00\x04")
            self.assertTrue(is_7z_archive(sz_path))
            self.assertEqual(pick_primary_7z_member(["README.txt", "linux.iso"]), "linux.iso")

    def test_native_in_process_fat32_ext2_and_vds(self) -> None:
        from imaging.native_format import (
            build_vds_storage_script,
            format_ext2_in_process,
            format_fat32_in_process,
            verify_ext2_superblock,
            verify_fat32_boot_sector,
        )

        with tempfile.TemporaryDirectory() as tmp:
            fat_img = Path(tmp) / "fat32_test.img"
            fat_size = 40 * 1024 * 1024  # 40 MiB (> 33 MiB minimum for FAT32)
            fat_img.write_bytes(b"")
            with fat_img.open("wb") as fh:
                fh.truncate(fat_size)
            fat_sum = format_fat32_in_process(fat_img, size_bytes=fat_size, label="SMBOOT32", cluster_size=512)
            self.assertEqual(fat_sum.method, "in_process_fat32")
            self.assertTrue(verify_fat32_boot_sector(fat_img)[0])

            ext_img = Path(tmp) / "ext2_test.img"
            ext_size = 8 * 1024 * 1024
            with ext_img.open("wb") as fh:
                fh.truncate(ext_size)
            ext_sum = format_ext2_in_process(ext_img, size_bytes=ext_size, label="SMBOOTEXT", block_size=4096)
            self.assertEqual(ext_sum.method, "in_process_ext2")
            self.assertTrue(verify_ext2_superblock(ext_img)[0])

        vds_script = build_vds_storage_script(2, "gpt", "NTFS", "WIN11")
        self.assertIn("IsSystem", vds_script)
        self.assertIn("ConvertTo-Json", vds_script)
        self.assertIn("Format-Volume", vds_script)

    def test_windows_iso_fido_resolver(self) -> None:
        from imaging.windows_iso import (
            WINDOWS_RELEASE_CATALOG,
            WindowsIsoError,
            fetch_windows_skus,
            parse_download_link_response,
            resolve_windows_download_link,
        )

        rel = WINDOWS_RELEASE_CATALOG[0]
        sku_json = json.dumps({"Skus": [{"Id": "101", "Language": "English", "LocalizedLanguage": "English"}]})
        link_json = json.dumps(
            {
                "ProductDownloadOptions": [
                    {"DownloadType": "IsoX64", "Uri": "https://software.download.prss.microsoft.com/dbazure/Win11_24H2_x64.iso"},
                    {"DownloadType": "IsoArm64", "Uri": "https://software.download.prss.microsoft.com/dbazure/Win11_24H2_arm64.iso"},
                ]
            }
        )

        def _mock_get(url: str, **kwargs) -> str:
            if "getskuinformationbyproductedition" in url:
                return sku_json
            if "GetProductDownloadLinksBySku" in url:
                return link_json
            return ""

        sid, skus = fetch_windows_skus(rel, http_get=_mock_get)
        self.assertEqual(len(skus), 1)
        resolved = resolve_windows_download_link(rel, skus[0], sid, http_get=_mock_get)
        self.assertTrue(resolved.url.startswith("https://"))
        self.assertIn("x64.iso", resolved.url)

        # Plain HTTP URLs must be ignored/rejected
        with self.assertRaises(WindowsIsoError):
            parse_download_link_response(json.dumps({"ProductDownloadOptions": [{"Uri": "http://bad/win.iso"}]}))
        # Microsoft error payloads raise WindowsIsoError
        with self.assertRaises(WindowsIsoError):
            parse_download_link_response(json.dumps({"Errors": [{"Value": "Sentinel rate limit"}]}))

    def test_offline_bootloader_bundle_export_import_verify(self) -> None:
        from bootloader.offline_bundle import (
            export_offline_bundle,
            import_offline_bundle,
            verify_offline_bundle,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src = tmp_dir / "src_bundle"
            src.mkdir()
            (src / "uefi-ntfs.img").write_bytes(b"\x55\xAA" + (b"\x42" * (300 * 1024)))
            (src / "THIRD_PARTY_NOTICES.md").write_text("# Third Party Notices\nGPL-2.0\n", encoding="utf-8")

            archive = tmp_dir / "smartboot-offline.tar.gz"
            export_offline_bundle(
                src,
                archive,
                entries={
                    "uefi-ntfs.img": {
                        "license": "GPL-2.0",
                        "component": "pbatard/uefi-ntfs",
                        "version": "v2.9",
                        "source_url": "https://github.com/pbatard/uefi-ntfs/releases/tag/v2.9",
                    }
                },
            )
            self.assertTrue(archive.is_file())

            fake_app = tmp_dir / "app"
            dest_bundle = fake_app / "res" / "bootloaders" / "offline"
            res = import_offline_bundle(archive, dest_bundle)
            self.assertTrue(res.valid)
            self.assertIn("uefi-ntfs.img", res.verified_files)
            self.assertTrue(BootloaderInstaller(fake_app).has_verified_uefi_ntfs())

            # Tampered bundle file fails verification
            (dest_bundle / "uefi-ntfs.img").write_bytes(b"\x99" * (300 * 1024))
            bad_res = verify_offline_bundle(dest_bundle)
            self.assertFalse(bad_res.valid)
            self.assertFalse(BootloaderInstaller(fake_app).has_verified_uefi_ntfs())

    def test_container_image_helpers_and_writer_dispatch(self) -> None:
        from imaging.containers import describe_container_image, inspect_container_image
        from imaging.safety import CanonicalDiskIdentity

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # Minimal FFU
            manifest = b"DevicePlatformId=SmartBoot.CI\nSectorSize=512\n"
            sec = struct.pack("<I12sIIII", 32, b"SignedImage ", 128, 0x800C, 0, 0)
            pad = b"\x00" * (128 * 1024 - len(sec))
            img = struct.pack("<I12sII", 24, b"ImageFlash  ", len(manifest), 128 * 1024) + manifest
            ffu = tmp_dir / "device.ffu"
            ffu.write_bytes(sec + pad + img)

            data = inspect_container_image(ffu)
            self.assertIsNotNone(data)
            self.assertEqual(data["container_type"], "FFU")
            self.assertIn("SmartBoot.CI", describe_container_image(ffu) or "")

            # Writer dispatches .ffu to apply_ffu_image on Windows PhysicalDrive targets
            dev = UsbDevice(r"\\.\PhysicalDrive3", "USB Drive", 8 * 1024**3)
            fake_id = CanonicalDiskIdentity(
                platform="win32",
                canonical_disk=r"\\.\PhysicalDrive3",
                realpath=r"\\.\PhysicalDrive3",
                disk_number=3,
                disk_size=8 * 1024**3,
            )
            writer = ImageWriter(BootloaderInstaller(ROOT))
            logs: list[str] = []
            with (
                mock.patch("imaging.writer.assert_safe_target_device", return_value=fake_id),
                mock.patch("imaging.writer.detect_device_locks", return_value=[]),
                mock.patch("imaging.writer.apply_ffu_image", return_value="dism.exe") as mock_ffu,
            ):
                writer.run(
                    WriteRequest(image=ffu, device=dev, scheme="gpt"),
                    lambda _p: None,
                    logs.append,
                    threading.Event(),
                )
            mock_ffu.assert_called_once_with(ffu, 3)
            self.assertTrue(any("FFU image applied" in line for line in logs))

    def test_formatter_in_process_fat32_and_ext2_fallbacks(self) -> None:
        from imaging.native_format import verify_ext2_superblock, verify_fat32_boot_sector

        dev = UsbDevice("/dev/sdb", "Removable USB", 64 * 1024**2)
        with tempfile.TemporaryDirectory() as tmp:
            part_img = Path(tmp) / "part1.img"
            part_size = 40 * 1024 * 1024
            with part_img.open("wb") as fh:
                fh.truncate(part_size)

            good_parted_m = (
                "BYT;\n"
                "/dev/sdb:67108864B:scsi:512:512:msdos:USB Flash:;\n"
                f"1:1048576B:{1048576 + part_size - 1}B:{part_size}B:fat32::boot;\n"
            )

            def _runner(argv, **kwargs):
                if "print" in argv and "-m" in argv:
                    return subprocess.CompletedProcess(argv, 0, good_parted_m, "")
                return subprocess.CompletedProcess(argv, 0, "", "")

            for fs, verifier in (("FAT32", verify_fat32_boot_sector), ("ext2", verify_ext2_superblock)):
                logs: list[str] = []
                # Provide parted only (no mkfs.vfat / mkfs.ext2) -> must fall back to in-process formatter
                with (
                    mock.patch("sys.platform", "linux"),
                    mock.patch("imaging.safety._read_proc_mounts", return_value=[("/dev/nvme0n1p1", "/")]),
                    mock.patch("imaging.formatter.get_mounted_sources_for_disk", return_value=[]),
                    mock.patch("os.path.exists", return_value=True),
                    mock.patch("shutil.which", side_effect=lambda n: f"/sbin/{n}" if n in ("parted", "mount") else None),
                    mock.patch("subprocess.run", side_effect=_runner),
                    mock.patch("imaging.native_format.format_fat32_in_process", wraps=__import__("imaging.native_format", fromlist=["format_fat32_in_process"]).format_fat32_in_process),
                ):
                    # Redirect /dev/sdb1 writes cleanly to temp file
                    real_path = Path

                    def _redirect_path(p):
                        if str(p) == "/dev/sdb1":
                            return part_img
                        return real_path(p)

                    with mock.patch("imaging.formatter.Path", side_effect=_redirect_path):
                        mnt = DiskFormatter("linux").format_device(
                            dev,
                            "mbr",
                            fs,
                            "INPROC",
                            extended_label_icon=False,
                            log=logs.append,
                        )
                        shutil.rmtree(mnt, ignore_errors=True)
                self.assertTrue(verifier(part_img)[0], f"In-process fallback failed verification for {fs}")
                self.assertTrue(any("in-process" in line.lower() for line in logs))

    def test_gui_secureboot_warning_banner_and_continue_gate(self) -> None:
        from types import SimpleNamespace
        from PyQt6.QtWidgets import QApplication
        from gui.main_window import MainWindow

        _app = QApplication.instance() or QApplication([])
        win = MainWindow(ROOT, auto_scan=False)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                iso = Path(tmp) / "revoked_sample.iso"
                iso.write_bytes(b"ISO")
                win._selected_image = iso
                fake_report = SimpleNamespace(
                    path=str(tmp + "/EFI/BOOT/bootx64.efi"),
                    dbx_revoked=True,
                    sbat_status="ok",
                )
                win._on_security_audited(iso, [fake_report])
                self.assertFalse(win.security_banner.isHidden())
                self.assertIn("revoked bootloader", win.security_banner_label.text())
                win._dismiss_security_banner()
                self.assertTrue(win.security_banner.isHidden())
                self.assertTrue(win._secureboot_warning_dismissed)
        finally:
            win.close()

    def test_headless_cli_subcommands(self) -> None:
        import cli
        import io
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as tmp:
            iso = Path(tmp) / "cli_test.iso"
            _make_minimal_iso(iso, label="CLI_ISO")

            def _run_cli(argv: list[str]) -> tuple[int, str]:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code = cli.main(argv)
                return code, buf.getvalue()

            code, out = _run_cli(["hash", str(iso), "--algo", "sha256", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(len(json.loads(out)["sha256"]), 64)

            code, out = _run_cli(["inspect", str(iso), "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["volume_label"], "CLI_ISO")

            code, out = _run_cli(["fetch-windows", "--list-releases", "--json"])
            self.assertEqual(code, 0)
            self.assertGreaterEqual(len(json.loads(out)["releases"]), 1)

            code, out = _run_cli(["bootloader-status", "--json"])
            self.assertEqual(code, 0)
            self.assertIn("offline_bundle", json.loads(out))

            fake_dev = UsbDevice("/dev/sdz", "Mock USB", 8 * 1024**3)
            with mock.patch("usb.devices.list_usb_devices", return_value=[fake_dev]):
                code, out = _run_cli(["list-devices", "--json"])
                self.assertEqual(code, 0)
                token = json.loads(out)["devices"][0]["confirmation_token"]

                code, out = _run_cli(["write", "--image", str(iso), "--device", "/dev/sdz", "--dry-run", "--json"])
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["confirmation_token_required"], token)

                # Without --confirm token, destructive write MUST be refused (exit code 3)
                code, _ = _run_cli(["write", "--image", str(iso), "--device", "/dev/sdz", "--confirm", "WRONG"])
                self.assertEqual(code, 3)

    def test_packaging_configs_present(self) -> None:
        required = [
            ROOT / "pyproject.toml",
            ROOT / "cli.py",
            ROOT / "packaging" / "smartboot.spec",
            ROOT / "packaging" / "windows" / "smartboot.iss",
            ROOT / "packaging" / "linux" / "build_appimage.sh",
            ROOT / "packaging" / "linux" / "smartboot.desktop",
            ROOT / "packaging" / "RELEASE.md",
        ]
        for path in required:
            self.assertTrue(path.is_file(), f"Missing packaging/release file: {path}")
        release_md = (ROOT / "packaging" / "RELEASE.md").read_text(encoding="utf-8")
        self.assertIn("not** part of SmartBoot release builds", release_md)


if __name__ == "__main__":
    unittest.main()
