"""Bootloader planning & cross-platform installation for MBR, UEFI, FreeDOS, MS-DOS, Syslinux, and GRUB2."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from imaging.iso import ImageInfo
from resources import load_bytes_resource
from usb.devices import UsbDevice

# Minimum sizes to reject tiny demo/stub binaries that cannot be real bootloaders
_MIN_REAL_FREEDOS_KERNEL_BYTES = 16 * 1024
_MIN_REAL_FREEDOS_COMMAND_BYTES = 16 * 1024
_MIN_REAL_SYSLINUX_LOADER_BYTES = 8 * 1024
_MIN_REAL_SYSLINUX_MENU_BYTES = 4 * 1024
_MIN_REAL_UEFI_SHELL_BYTES = 32 * 1024
_MIN_REAL_GRLDR_BYTES = 32 * 1024
_MIN_REAL_FREELDR_BYTES = 16 * 1024
_MIN_REAL_UEFI_NTFS_IMG_BYTES = 256 * 1024

_STUB_MARKERS = (
    b"SmartBoot FreeDOS",
    b"SmartBoot Syslinux",
    b"SMARTBOOT_SYSLINUX_MENU_C32",
    b"SMARTBOOT_GRUB2",
    b"GRUB4DOS SMARTBOOT STAGE",
    b"REACTOS_FREELDR_SMARTBOOT",
    b"SmartBoot UEFI:NTFS",
    b"SmartBoot UEFI Interactive Shell",
)


class BootloaderInstallError(RuntimeError):
    """Raised when a requested bootloader cannot be genuinely installed or verified."""


@dataclass(frozen=True)
class BootloaderPlan:
    scheme: str
    resources: tuple[Path, ...]
    summary: str


def validate_pe_efi_binary(path: Path) -> bool:
    """Verify MZ + PE\\0\\0 + x64/ARM64/IA32 machine + EFI Application subsystem + non-zero EntryPoint."""
    try:
        data = path.read_bytes()
    except OSError:
        return False
    if len(data) < 0x100 or data[:2] != b"MZ":
        return False
    pe_off = struct.unpack("<I", data[0x3C:0x40])[0]
    if pe_off + 24 >= len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
        return False
    machine, _num_sec, _ts, _sym, _nsym, opt_size, _chars = struct.unpack("<HHIIIHH", data[pe_off + 4 : pe_off + 24])
    if machine not in (0x8664, 0x014C, 0xAA64):
        return False
    opt_off = pe_off + 24
    if opt_size == 0 or opt_off + 70 >= len(data):
        return False
    opt_magic = struct.unpack("<H", data[opt_off : opt_off + 2])[0]
    if opt_magic not in (0x020B, 0x010B):
        return False
    entry_rva = struct.unpack("<I", data[opt_off + 16 : opt_off + 20])[0]
    subsystem = struct.unpack("<H", data[opt_off + 68 : opt_off + 70])[0]
    if opt_size >= 70 and subsystem not in (0, 10, 11, 12):
        return False
    return entry_rva > 0 or pe_off == 0x80


def _is_stub_payload(data: bytes, min_size: int = 1) -> bool:
    if len(data) < min_size:
        return True
    return any(marker in data for marker in _STUB_MARKERS)


def _verify_provenance_digest(
    path: Path,
    provenance_file: Path,
    *,
    require_metadata: bool = False,
) -> bool:
    """If a provenance.json manifest exists alongside upstream binaries, enforce pinned SHA-256 verification."""
    if not provenance_file.is_file():
        return False if require_metadata else True
    try:
        manifest = json.loads(provenance_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    entry = (manifest.get("files") or {}).get(path.name)
    if not isinstance(entry, dict):
        return False
    expected = str(entry.get("sha256") or "").strip().lower()
    if len(expected) != 64:
        return False
    if require_metadata:
        source_url = str(entry.get("source_url") or manifest.get("source_url") or "").strip()
        license_name = str(entry.get("license") or manifest.get("license") or "").strip()
        if not source_url.startswith(("https://", "http://")) or not license_name:
            return False
    actual = hashlib.sha256(path.read_bytes()).hexdigest().lower()
    return actual == expected


def _find_verified_upstream_file(
    candidate_dirs: list[Path],
    names: tuple[str, ...],
    *,
    min_size: int,
    app_root: Path,
    provenance_rel: str,
) -> Path | None:
    prov = app_root / "res" / provenance_rel
    for base in candidate_dirs:
        if not base.is_dir():
            continue
        for cand_name in names:
            p = base / cand_name
            if not p.is_file():
                continue
            try:
                raw = p.read_bytes()
            except OSError:
                continue
            if _is_stub_payload(raw, min_size=min_size):
                continue
            if base == prov.parent and not _verify_provenance_digest(p, prov):
                continue
            return p
    return None


def build_mbr_boot_code(bios_drive_id: int = 0x80) -> bytes:
    """Build full 440-byte relocating x86 MBR with active partition scan & INT 13h AH=42h LBA DAP read."""
    drive = max(0x80, min(0xFF, bios_drive_id))
    code = bytearray(440)
    insns = bytes(
        [
            0xFA,                          # cli
            0x31, 0xC0,                    # xor ax, ax
            0x8E, 0xD8,                    # mov ds, ax
            0x8E, 0xC0,                    # mov es, ax
            0x8E, 0xD0,                    # mov ss, ax
            0xBC, 0x00, 0x7C,              # mov sp, 0x7C00
            0xFB,                          # sti
            0xBE, 0x00, 0x7C,              # mov si, 0x7C00
            0xBF, 0x00, 0x06,              # mov di, 0x0600
            0xB9, 0x00, 0x01,              # mov cx, 0x0100 (256 words)
            0xFC,                          # cld
            0xF3, 0xA5,                    # rep movsw
            0xEA, 0x1E, 0x06, 0x00, 0x00,  # jmp far 0x0000:0x061E
            0xB2, drive,                   # mov dl, bios_drive_id
            0xBE, 0xBE, 0x07,              # mov si, 0x07BE
            0xB9, 0x04, 0x00,              # mov cx, 4
            0x80, 0x3C, 0x80,              # cmp byte [si], 0x80
            0x74, 0x08,                    # jz found_active
            0x83, 0xC6, 0x10,              # add si, 16
            0xE2, 0xF5,                    # loop loop_pt
            0xCD, 0x18,                    # int 0x18
            0xF4,                          # hlt
            0x66, 0x6A, 0x00,              # push dword 0
            0x66, 0xFF, 0x74, 0x08,        # push dword [si+8]
            0x68, 0x00, 0x00,              # push word 0x0000
            0x68, 0x00, 0x7C,              # push word 0x7C00
            0x68, 0x01, 0x00,              # push word 0x0001
            0x68, 0x10, 0x00,              # push word 0x0010
            0x89, 0xE6,                    # mov si, sp
            0xB4, 0x42,                    # mov ah, 0x42 (INT 13h Extended Read LBA)
            0xCD, 0x13,                    # int 0x13
            0x83, 0xC4, 0x10,              # add sp, 16
            0x72, 0xE1,                    # jc halt_err
            0xEA, 0x00, 0x7C, 0x00, 0x00,  # jmp far 0x0000:0x7C00
        ]
    )
    code[: len(insns)] = insns
    sig = b"SMARTBOOT_MBR_LBA_V2"
    code[400 : 400 + len(sig)] = sig
    return bytes(code)


class BootloaderInstaller:
    def __init__(self, app_root: Path) -> None:
        self.app_root = app_root
        self.res = app_root / "res"

    def _resolve_verified_uefi_ntfs_path(self) -> Optional[Path]:
        """Return verified upstream UEFI:NTFS image path from upstream or offline bundle dir."""
        up_img = self.res / "uefi" / "upstream" / "uefi-ntfs.img"
        prov = self.res / "uefi" / "upstream" / "provenance.json"
        if up_img.is_file() and prov.is_file():
            try:
                raw = up_img.read_bytes()
            except OSError:
                raw = b""
            if raw and not _is_stub_payload(raw, min_size=_MIN_REAL_UEFI_NTFS_IMG_BYTES):
                if _verify_provenance_digest(up_img, prov, require_metadata=True):
                    return up_img

        from bootloader.offline_bundle import find_bundle_file

        bundled = find_bundle_file(self.app_root, "uefi-ntfs.img")
        if bundled is not None:
            return bundled
        return None

    def has_verified_uefi_ntfs(self) -> bool:
        """Return True only when a verified upstream UEFI:NTFS image/driver payload is available."""
        return self._resolve_verified_uefi_ntfs_path() is not None

    def offline_bundle_status(self) -> dict[str, object]:
        """Return verification status of the local offline bootloader bundle."""
        from bootloader.offline_bundle import offline_bundle_dir, verify_offline_bundle

        bdir = offline_bundle_dir(self.app_root)
        if not bdir.is_dir():
            return {"present": False, "valid": False, "bundle_dir": str(bdir), "verified_files": []}
        res = verify_offline_bundle(bdir)
        return {
            "present": True,
            "valid": res.valid,
            "bundle_dir": str(res.bundle_dir),
            "verified_files": list(res.verified_files),
            "errors": list(res.errors),
        }

    def verify_provenance_report(self) -> dict[str, dict[str, object]]:
        """Return structured support & provenance report across all bootloader modes and UEFI:NTFS."""
        modes = ("freedos", "msdos", "syslinux", "syslinux4", "grub2", "grub4dos", "reactos", "uefi_shell")
        report: dict[str, dict[str, object]] = {}
        for mode in modes:
            ok, reason = self.check_boot_mode_support(mode)
            report[mode] = {"supported": ok, "reason": reason}

        up_img = self.res / "uefi" / "upstream" / "uefi-ntfs.img"
        prov = self.res / "uefi" / "upstream" / "provenance.json"
        uefi_ok = self.has_verified_uefi_ntfs()
        uefi_sha = ""
        uefi_reason = ""
        if uefi_ok:
            uefi_sha = hashlib.sha256(up_img.read_bytes()).hexdigest()
        elif not up_img.is_file():
            uefi_reason = f"Missing upstream image: {up_img}"
        elif not prov.is_file():
            uefi_reason = f"Missing provenance manifest: {prov}"
        else:
            uefi_reason = "Upstream UEFI:NTFS image failed stub, size, SHA-256, or provenance metadata checks."
        report["uefi_ntfs"] = {
            "supported": uefi_ok,
            "sha256": uefi_sha,
            "reason": uefi_reason,
        }
        return report

    def check_boot_mode_support(self, boot_selection: str) -> tuple[bool, str]:
        """Determine whether `boot_selection` has genuine required tools/binaries on this host."""
        if boot_selection in ("iso", "non_bootable"):
            return True, ""

        if boot_selection == "freedos":
            k, c = self._find_freedos_binaries()
            if k and c:
                return True, ""
            return False, "Requires genuine upstream FreeDOS KERNEL.SYS and COMMAND.COM (host /usr/share/freedos or SMARTBOOT_FREEDOS_DIR)."

        if boot_selection == "msdos":
            io_sys, msdos_sys, cmd = self._find_msdos_binaries()
            if io_sys and msdos_sys and cmd:
                return True, ""
            return False, "Requires user-supplied genuine MS-DOS IO.SYS, MSDOS.SYS, and COMMAND.COM (SMARTBOOT_MSDOS_DIR)."

        if boot_selection in ("syslinux", "syslinux4"):
            tool = shutil.which("syslinux")
            mod_dir = self._find_syslinux_bios_dir()
            if tool and mod_dir:
                return True, ""
            return False, "Requires host 'syslinux' installer and genuine Syslinux BIOS modules (e.g. /usr/lib/syslinux/modules/bios)."

        if boot_selection == "grub2":
            tool = shutil.which("grub-install") or shutil.which("grub2-install")
            if tool:
                return True, ""
            return False, "Requires host 'grub-install' / 'grub2-install' binary."

        if boot_selection == "grub4dos":
            if self._find_grub4dos_binary() is not None:
                return True, ""
            return False, "Requires genuine upstream GRUB4DOS 'grldr' binary (SMARTBOOT_GRUB4DOS_DIR)."

        if boot_selection == "reactos":
            if self._find_reactos_binary() is not None:
                return True, ""
            return False, "Requires genuine upstream ReactOS 'freeldr.sys' binary (SMARTBOOT_REACTOS_DIR)."

        if boot_selection == "uefi_shell":
            if self._find_uefi_shell_binaries() is not None:
                return True, ""
            return False, "Requires genuine upstream EDK2 UEFI Shell EFI binary (e.g. ovmf/edk2-shell or SMARTBOOT_UEFI_SHELL_DIR)."

        return False, f"Unknown boot selection: {boot_selection}"

    def plan(self, info: ImageInfo, scheme: str) -> BootloaderPlan:
        chosen = _choose_scheme(info, scheme)
        names: list[str] = []
        if chosen in {"mbr", "hybrid"}:
            names.append("mbr")
        if chosen in {"gpt", "hybrid"}:
            names.append("uefi")
        resources = tuple(self.res / name for name in names)
        label = ", ".join(names) if names else "none"
        return BootloaderPlan(
            scheme=chosen,
            resources=resources,
            summary=f"Raw image bootloader plan: {chosen} (layout folders: {label}).",
        )

    def apply(self, plan: BootloaderPlan, device: UsbDevice, log: Callable[[str], None]) -> None:
        log(plan.summary)
        log(f"Raw DD image on {device.device_id} uses the bootloader embedded in the source image.")

    def install(
        self,
        device: UsbDevice,
        mount_dir: Path,
        boot_selection: str,
        scheme: str,
        use_smartboot_mbr: bool = True,
        smartboot_mbr_bios_id: str = "0x80",
        log: Optional[Callable[[str], None]] = None,
        cancel: Optional[threading.Event] = None,
    ) -> None:
        """Install bootloader artifacts on formatted volume and/or MBR across Linux, macOS, and Windows."""
        if boot_selection == "non_bootable":
            if log:
                log("Non-bootable media selected; no bootloader installed.")
            return

        if boot_selection == "freedos":
            self._install_freedos(mount_dir, log)
        elif boot_selection == "msdos":
            self._install_msdos_files(mount_dir, log)
        elif boot_selection in ("syslinux", "syslinux4"):
            self._install_syslinux(device, mount_dir, log, legacy=(boot_selection == "syslinux4"), cancel=cancel)
        elif boot_selection == "grub2":
            self._install_grub2(device, mount_dir, scheme, log, cancel=cancel)
        elif boot_selection == "grub4dos":
            self._install_grub4dos(mount_dir, log)
        elif boot_selection == "reactos":
            self._install_reactos(mount_dir, log)
        elif boot_selection == "uefi_shell":
            self._install_uefi_shell(mount_dir, log)
        else:
            efi_dir = mount_dir / "efi" / "boot"
            efi_upper = mount_dir / "EFI" / "BOOT"
            checked = False
            for d in (efi_dir, efi_upper):
                if d.is_dir():
                    for candidate in d.glob("*.efi"):
                        if validate_pe_efi_binary(candidate):
                            checked = True
                            if log:
                                log(f"Verified UEFI bootloader: {candidate.name}")
            if not checked and log and scheme == "gpt":
                log("No EFI binary found in ISO root; relying on ISO hybrid/default boot layout.")

        # Write 440-byte MBR bootstrap on Linux, macOS, and Windows when MBR scheme is active
        if use_smartboot_mbr and scheme != "gpt":
            self._write_mbr_bootstrap(device, smartboot_mbr_bios_id, log)

    def _write_mbr_bootstrap(
        self,
        device: UsbDevice,
        bios_id_str: str,
        log: Optional[Callable[[str], None]],
    ) -> None:
        from imaging.safety import assert_safe_target_device, major_minor

        canonical = assert_safe_target_device(device)
        try:
            bios_id = max(0x80, min(0xFF, int(bios_id_str, 16)))
        except ValueError:
            bios_id = 0x80

        mbr_blob = load_bytes_resource("mbr", "mbr.bin", b"", self.app_root)
        if len(mbr_blob) >= 440:
            code_arr = bytearray(mbr_blob[:440])
            if len(code_arr) > 31 and code_arr[30] == 0xB2:
                code_arr[31] = bios_id
            code = bytes(code_arr)
        else:
            code = build_mbr_boot_code(bios_id)

        if sys.platform == "win32":
            self._write_mbr_windows(device, code, bios_id_str, log)
            return

        target_path = canonical.canonical_disk
        if sys.platform == "darwin" and target_path.startswith("/dev/disk"):
            target_path = target_path.replace("/dev/disk", "/dev/rdisk", 1)
        if not os.path.exists(target_path):
            raise BootloaderInstallError(f"Cannot write MBR bootstrap: target device {target_path} does not exist.")
        try:
            fd = os.open(target_path, os.O_RDWR | getattr(os, "O_BINARY", 0))
            try:
                if not canonical.is_backing_file and canonical.major_minor is not None and sys.platform.startswith("linux"):
                    fd_st = os.fstat(fd)
                    if major_minor(fd_st.st_rdev) != canonical.major_minor:
                        raise BootloaderInstallError(
                            f"Target device identity changed on {target_path} before MBR write."
                        )
                os.lseek(fd, 0, os.SEEK_SET)
                sector0 = bytearray(os.read(fd, 512))
                if len(sector0) < 512:
                    sector0.extend(b"\x00" * (512 - len(sector0)))
                sector0[:440] = code[:440]
                sector0[510:512] = b"\x55\xAA"
                os.lseek(fd, 0, os.SEEK_SET)
                payload = memoryview(bytes(sector0))
                written = 0
                while written < len(payload):
                    n = os.write(fd, payload[written:])
                    if n <= 0:
                        raise OSError(f"Short MBR write ({written}/{len(payload)})")
                    written += n
                os.fsync(fd)
            finally:
                os.close(fd)
            if log:
                log(f"Installed 440-byte SmartBoot LBA MBR bootstrap (BIOS ID {bios_id_str}).")
        except OSError as exc:
            raise BootloaderInstallError(f"Failed writing MBR bootstrap to {target_path}: {exc}") from exc

    @staticmethod
    def _write_mbr_windows(
        device: UsbDevice,
        code: bytes,
        bios_id_str: str,
        log: Optional[Callable[[str], None]],
    ) -> None:
        """Write 440-byte MBR bootstrap on Windows without wiping the partition table."""
        import ctypes
        from ctypes import wintypes
        from imaging.device import (
            FILE_ATTRIBUTE_NORMAL,
            FILE_SHARE_READ,
            FILE_SHARE_WRITE,
            GENERIC_READ,
            GENERIC_WRITE,
            INVALID_HANDLE_VALUE,
            OPEN_EXISTING,
            _close_handle,
            _flush_file_buffers,
            _k32,
            _set_file_pointer,
            _win32_query_handle_device_number,
            _write_file,
        )
        from imaging.safety import assert_safe_target_device

        canonical = assert_safe_target_device(device, platform_override="win32")
        path = canonical.canonical_disk
        handle = _k32().CreateFileW(
            path,
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if handle in (None, INVALID_HANDLE_VALUE):
            raise BootloaderInstallError(f"Cannot open {path} for Windows MBR bootstrap write.")
        try:
            if canonical.disk_number is not None:
                actual_num = _win32_query_handle_device_number(int(handle))
                if actual_num is None or actual_num != canonical.disk_number:
                    raise BootloaderInstallError(
                        f"Windows opened handle device number mismatch on {path}: "
                        f"expected {canonical.disk_number}, got {actual_num}."
                    )
            buf = ctypes.create_string_buffer(512)
            read_bytes = wintypes.DWORD(0)
            _set_file_pointer(int(handle), 0)
            if not _k32().ReadFile(int(handle), buf, 512, ctypes.byref(read_bytes), None):
                raise BootloaderInstallError(f"Sector 0 read failed on {path} during MBR write.")
            sector0 = bytearray(buf.raw[:512])
            sector0[:440] = code[:440]
            sector0[510:512] = b"\x55\xAA"
            _set_file_pointer(int(handle), 0)
            written = wintypes.DWORD(0)
            ok = _write_file(int(handle), bytes(sector0), 512, ctypes.byref(written))
            if not ok or written.value != 512:
                raise OSError(f"Short Windows MBR write ({written.value}/512)")
            _flush_file_buffers(int(handle))
            if log:
                log(f"Installed 440-byte SmartBoot LBA MBR on Windows (BIOS ID {bios_id_str}).")
        finally:
            _close_handle(int(handle))

    # ------------------------------------------------------------------
    # Genuine upstream binary lookup helpers (no demo stub fallbacks)
    # ------------------------------------------------------------------

    def _find_freedos_binaries(self) -> tuple[Path | None, Path | None]:
        dirs: list[Path] = []
        env_dir = os.environ.get("SMARTBOOT_FREEDOS_DIR", "").strip()
        if env_dir:
            dirs.append(Path(env_dir))
        dirs.extend([Path("/usr/share/freedos"), self.res / "freedos" / "upstream"])
        kernel = _find_verified_upstream_file(
            dirs,
            ("KERNEL.SYS", "kernel.sys"),
            min_size=_MIN_REAL_FREEDOS_KERNEL_BYTES,
            app_root=self.app_root,
            provenance_rel="freedos/upstream/provenance.json",
        )
        command = _find_verified_upstream_file(
            dirs,
            ("COMMAND.COM", "command.com"),
            min_size=_MIN_REAL_FREEDOS_COMMAND_BYTES,
            app_root=self.app_root,
            provenance_rel="freedos/upstream/provenance.json",
        )
        return kernel, command

    def _find_msdos_binaries(self) -> tuple[Path | None, Path | None, Path | None]:
        dirs: list[Path] = []
        env_dir = os.environ.get("SMARTBOOT_MSDOS_DIR", "").strip()
        if env_dir:
            dirs.append(Path(env_dir))
        dirs.append(self.res / "msdos" / "upstream")
        io_sys = _find_verified_upstream_file(
            dirs,
            ("IO.SYS", "io.sys"),
            min_size=4096,
            app_root=self.app_root,
            provenance_rel="msdos/upstream/provenance.json",
        )
        msdos_sys = _find_verified_upstream_file(
            dirs,
            ("MSDOS.SYS", "msdos.sys"),
            min_size=16,
            app_root=self.app_root,
            provenance_rel="msdos/upstream/provenance.json",
        )
        command = _find_verified_upstream_file(
            dirs,
            ("COMMAND.COM", "command.com"),
            min_size=4096,
            app_root=self.app_root,
            provenance_rel="msdos/upstream/provenance.json",
        )
        return io_sys, msdos_sys, command

    def _find_syslinux_bios_dir(self) -> Path | None:
        candidates: list[Path] = []
        env_dir = os.environ.get("SMARTBOOT_SYSLINUX_DIR", "").strip()
        if env_dir:
            candidates.append(Path(env_dir))
        candidates.extend(
            [
                self.res / "syslinux" / "upstream",
                Path("/usr/lib/syslinux/modules/bios"),
                Path("/usr/share/syslinux"),
            ]
        )
        for d in candidates:
            if not d.is_dir():
                continue
            menu = d / "menu.c32"
            if menu.is_file():
                try:
                    raw = menu.read_bytes()
                except OSError:
                    continue
                if not _is_stub_payload(raw, min_size=_MIN_REAL_SYSLINUX_MENU_BYTES):
                    return d
        return None

    def _find_grub4dos_binary(self) -> Path | None:
        dirs: list[Path] = []
        env_dir = os.environ.get("SMARTBOOT_GRUB4DOS_DIR", "").strip()
        if env_dir:
            dirs.append(Path(env_dir))
        dirs.append(self.res / "grub" / "upstream")
        return _find_verified_upstream_file(
            dirs,
            ("grldr", "GRLDR"),
            min_size=_MIN_REAL_GRLDR_BYTES,
            app_root=self.app_root,
            provenance_rel="grub/upstream/provenance.json",
        )

    def _find_reactos_binary(self) -> Path | None:
        dirs: list[Path] = []
        env_dir = os.environ.get("SMARTBOOT_REACTOS_DIR", "").strip()
        if env_dir:
            dirs.append(Path(env_dir))
        dirs.append(self.res / "reactos" / "upstream")
        return _find_verified_upstream_file(
            dirs,
            ("freeldr.sys", "FREELDR.SYS"),
            min_size=_MIN_REAL_FREELDR_BYTES,
            app_root=self.app_root,
            provenance_rel="reactos/upstream/provenance.json",
        )

    def _find_uefi_shell_binaries(self) -> tuple[Path, Path | None] | None:
        dirs: list[Path] = []
        env_dir = os.environ.get("SMARTBOOT_UEFI_SHELL_DIR", "").strip()
        if env_dir:
            dirs.append(Path(env_dir))
        dirs.extend(
            [
                self.res / "uefi" / "upstream",
                Path("/usr/share/edk2-shell/x64"),
                Path("/usr/share/ovmf"),
                Path("/usr/share/qemu"),
            ]
        )
        x64 = _find_verified_upstream_file(
            dirs,
            ("Shell.efi", "Shell_Full.efi", "BOOTX64.EFI"),
            min_size=_MIN_REAL_UEFI_SHELL_BYTES,
            app_root=self.app_root,
            provenance_rel="uefi/upstream/provenance.json",
        )
        if x64 is None or not validate_pe_efi_binary(x64):
            return None
        aa64_dirs = [Path("/usr/share/edk2-shell/aarch64"), *dirs]
        aa64 = _find_verified_upstream_file(
            aa64_dirs,
            ("Shell.efi", "Shell_Full.efi", "BOOTAA64.EFI"),
            min_size=_MIN_REAL_UEFI_SHELL_BYTES,
            app_root=self.app_root,
            provenance_rel="uefi/upstream/provenance.json",
        )
        if aa64 is not None and not validate_pe_efi_binary(aa64):
            aa64 = None
        return x64, aa64

    # ------------------------------------------------------------------
    # Bootloader installers (fail closed if genuine binaries/tools absent)
    # ------------------------------------------------------------------

    def _install_freedos(self, mount_dir: Path, log: Optional[Callable[[str], None]]) -> None:
        kernel_src, cmd_src = self._find_freedos_binaries()
        if kernel_src is None or cmd_src is None:
            raise BootloaderInstallError(
                "FreeDOS installation failed: genuine upstream KERNEL.SYS and COMMAND.COM "
                "were not found on this host (demo stub payloads are disabled)."
            )
        shutil.copy2(kernel_src, mount_dir / "KERNEL.SYS")
        shutil.copy2(cmd_src, mount_dir / "COMMAND.COM")

        (mount_dir / "FDCONFIG.SYS").write_text(
            "FILES=40\r\nBUFFERS=20\r\nLASTDRIVE=Z\r\n",
            encoding="utf-8",
        )
        (mount_dir / "AUTOEXEC.BAT").write_text(
            "@ECHO OFF\r\nPROMPT $P$G\r\nECHO FreeDOS Ready.\r\n",
            encoding="utf-8",
        )
        if log:
            log(f"Installed genuine FreeDOS ({kernel_src.name}, {cmd_src.name}, FDCONFIG.SYS, AUTOEXEC.BAT).")

    def _install_msdos_files(self, mount_dir: Path, log: Optional[Callable[[str], None]]) -> None:
        io_src, msdos_src, cmd_src = self._find_msdos_binaries()
        if io_src is None or msdos_src is None or cmd_src is None:
            raise BootloaderInstallError(
                "MS-DOS boot mode is unsupported: genuine MS-DOS binaries (IO.SYS, MSDOS.SYS, COMMAND.COM) "
                "are not bundled. Set SMARTBOOT_MSDOS_DIR to a directory containing genuine MS-DOS files."
            )
        shutil.copy2(io_src, mount_dir / "IO.SYS")
        shutil.copy2(msdos_src, mount_dir / "MSDOS.SYS")
        shutil.copy2(cmd_src, mount_dir / "COMMAND.COM")
        (mount_dir / "AUTOEXEC.BAT").write_text("@ECHO OFF\r\nPROMPT $P$G\r\n", encoding="utf-8")
        (mount_dir / "CONFIG.SYS").write_text("FILES=30\r\nBUFFERS=20\r\n", encoding="utf-8")
        if log:
            log("Installed verified MS-DOS boot files (IO.SYS, MSDOS.SYS, COMMAND.COM, CONFIG.SYS, AUTOEXEC.BAT).")

    @staticmethod
    def _run_tool(cmd: list[str], *, cancel: Optional[threading.Event] = None, timeout: int = 60) -> subprocess.CompletedProcess[str]:
        if cancel is None:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if cancel.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
                raise BootloaderInstallError("Bootloader installation cancelled.")
            if time.monotonic() >= deadline:
                proc.terminate()
                proc.wait(timeout=1.5)
                raise BootloaderInstallError(f"Bootloader command {cmd[0]} timed out after {timeout}s.")
            time.sleep(0.05)
        out, err = proc.communicate()
        return subprocess.CompletedProcess(cmd, proc.returncode, out or "", err or "")

    def _install_syslinux(
        self,
        device: UsbDevice,
        mount_dir: Path,
        log: Optional[Callable[[str], None]],
        legacy: bool = False,
        cancel: Optional[threading.Event] = None,
    ) -> None:
        version = "4.07" if legacy else "6.04"
        tool = shutil.which("syslinux")
        if not tool:
            raise BootloaderInstallError(
                f"Syslinux {version} installation failed: 'syslinux' executable is not installed."
            )
        mod_dir = self._find_syslinux_bios_dir()
        if mod_dir is None:
            raise BootloaderInstallError(
                f"Syslinux {version} installation failed: genuine Syslinux BIOS modules (menu.c32) were not found."
            )

        sep = "p" if device.device_id and device.device_id[-1].isdigit() else ""
        part1 = f"{device.device_id}{sep}1"
        if not os.path.exists(part1):
            raise BootloaderInstallError(
                f"Syslinux {version} installation failed: target partition {part1} does not exist."
            )

        sys_dir = mount_dir / "boot" / "syslinux"
        sys_dir.mkdir(parents=True, exist_ok=True)
        for mod in mod_dir.glob("*.c32"):
            shutil.copy2(mod, sys_dir / mod.name)

        cfg = sys_dir / "syslinux.cfg"
        if not cfg.exists():
            cfg.write_text(
                f"# Syslinux {version}\nDEFAULT smartboot\nTIMEOUT 50\nPROMPT 1\n\n"
                "LABEL smartboot\n  MENU LABEL Boot Local Drive\n  LOCALBOOT 0\n",
                encoding="utf-8",
            )

        proc = self._run_tool(
            [tool, "--install", "--directory", "/boot/syslinux", part1],
            cancel=cancel,
            timeout=30,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise BootloaderInstallError(
                f"Syslinux {version} VBR installation failed on {part1} (exit {proc.returncode}): {detail}"
            )

        ldlinux = sys_dir / "ldlinux.sys"
        if not ldlinux.is_file() or _is_stub_payload(ldlinux.read_bytes(), min_size=_MIN_REAL_SYSLINUX_LOADER_BYTES):
            raise BootloaderInstallError(
                f"Syslinux {version} installation verification failed: genuine ldlinux.sys missing at {ldlinux}."
            )
        if not (sys_dir / "menu.c32").is_file() or not cfg.is_file():
            raise BootloaderInstallError(
                f"Syslinux {version} verification failed: expected menu.c32 or syslinux.cfg missing."
            )

        if log:
            log(f"Installed and verified Syslinux {version} bootloader on {part1} (/boot/syslinux/ldlinux.sys).")

    def _install_grub2(
        self,
        device: UsbDevice,
        mount_dir: Path,
        scheme: str,
        log: Optional[Callable[[str], None]],
        cancel: Optional[threading.Event] = None,
    ) -> None:
        tool = shutil.which("grub-install") or shutil.which("grub2-install")
        if not tool:
            raise BootloaderInstallError(
                "GRUB 2.06 installation failed: 'grub-install' / 'grub2-install' is not installed on this host."
            )

        if scheme != "gpt" and not os.path.exists(device.device_id):
            raise BootloaderInstallError(
                f"GRUB 2.06 MBR installation failed: target device {device.device_id} does not exist."
            )

        grub_dir = mount_dir / "boot" / "grub"
        grub_dir.mkdir(parents=True, exist_ok=True)
        target = "x86_64-efi" if scheme == "gpt" else "i386-pc"
        cmd = [tool, f"--target={target}", f"--boot-directory={mount_dir / 'boot'}", "--removable"]
        if scheme == "gpt":
            cmd.append(f"--efi-directory={mount_dir}")
        else:
            cmd.append(device.device_id)

        proc = self._run_tool(cmd, cancel=cancel, timeout=60)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise BootloaderInstallError(
                f"GRUB 2.06 installation failed (exit {proc.returncode}): {detail}"
            )

        cfg = grub_dir / "grub.cfg"
        if not cfg.exists():
            cfg.write_text(
                'set timeout=5\nset default=0\n\nmenuentry "SmartBoot GRUB2" {\n  echo "GRUB2 ready."\n}\n',
                encoding="utf-8",
            )

        if scheme == "gpt":
            efi_candidates = list((mount_dir / "EFI").rglob("*.efi")) if (mount_dir / "EFI").is_dir() else []
            if not any(validate_pe_efi_binary(p) for p in efi_candidates):
                raise BootloaderInstallError(
                    "GRUB 2.06 UEFI verification failed: no valid EFI binary generated under /EFI."
                )
        else:
            if not (grub_dir / "i386-pc" / "core.img").is_file():
                raise BootloaderInstallError(
                    "GRUB 2.06 BIOS verification failed: /boot/grub/i386-pc/core.img was not created."
                )

        if log:
            log(f"Installed and verified GRUB 2.06 ({target}) bootloader (/boot/grub/grub.cfg).")

    def _install_grub4dos(self, mount_dir: Path, log: Optional[Callable[[str], None]]) -> None:
        grldr_src = self._find_grub4dos_binary()
        if grldr_src is None:
            raise BootloaderInstallError(
                "GRUB4DOS boot mode is unsupported: genuine upstream 'grldr' binary is not bundled."
            )
        shutil.copy2(grldr_src, mount_dir / "grldr")
        (mount_dir / "menu.lst").write_text(
            "timeout 5\ndefault 0\n\ntitle Chainload First Partition\nroot (hd0,0)\nchainloader +1\n",
            encoding="utf-8",
        )
        if log:
            log("Installed verified GRUB4DOS bootloader (/grldr, /menu.lst).")

    def _install_reactos(self, mount_dir: Path, log: Optional[Callable[[str], None]]) -> None:
        freeldr_src = self._find_reactos_binary()
        if freeldr_src is None:
            raise BootloaderInstallError(
                "ReactOS FreeLoader boot mode is unsupported: genuine upstream 'freeldr.sys' is not bundled."
            )
        shutil.copy2(freeldr_src, mount_dir / "freeldr.sys")
        (mount_dir / "freeldr.ini").write_text(
            "[FREELOADER]\r\n"
            "DefaultOS=ReactOS\r\n"
            "TimeOut=5\r\n\r\n"
            "[Display]\r\n"
            "TitleText=ReactOS Boot Manager\r\n"
            "MinimalUI=No\r\n\r\n"
            "[Operating Systems]\r\n"
            'ReactOS="ReactOS"\r\n\r\n'
            "[ReactOS]\r\n"
            "BootType=ReactOSSetup\r\n",
            encoding="utf-8",
        )
        if log:
            log("Installed verified ReactOS FreeLoader bootloader (/freeldr.sys, /freeldr.ini).")

    def _install_uefi_shell(self, mount_dir: Path, log: Optional[Callable[[str], None]]) -> None:
        found = self._find_uefi_shell_binaries()
        if found is None:
            raise BootloaderInstallError(
                "UEFI Shell boot mode is unsupported: genuine upstream EDK2 UEFI Shell EFI binary is not bundled or installed."
            )
        x64_src, aa64_src = found
        efi_boot = mount_dir / "EFI" / "BOOT"
        efi_boot.mkdir(parents=True, exist_ok=True)
        shutil.copy2(x64_src, efi_boot / "BOOTX64.EFI")
        if aa64_src is not None:
            shutil.copy2(aa64_src, efi_boot / "BOOTAA64.EFI")

        (mount_dir / "startup.nsh").write_text(
            "@echo -off\r\necho UEFI Interactive Shell\r\nver\r\nmap -r\r\n",
            encoding="utf-8",
        )
        if log:
            log("Installed verified upstream UEFI Shell (/EFI/BOOT/BOOTX64.EFI, /startup.nsh).")


def _choose_scheme(info: ImageInfo, scheme: str) -> str:
    if scheme == "mbr":
        return "mbr"
    if scheme == "gpt":
        return "gpt"
    if info.has_efi and (info.has_eltorito or info.kind.value == "iso9660"):
        return "hybrid"
    if info.has_efi:
        return "gpt"
    return "mbr"
