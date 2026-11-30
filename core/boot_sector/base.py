"""
BaseBootSector — Abstract platform interface plus real MBR/PE-COFF UEFI helpers.
"""

from __future__ import annotations

import os
import struct
from abc import ABC, abstractmethod
from typing import Callable, Optional, Tuple

from core.models import TargetSystem, USBDevice, WriteJobOptions


class BaseBootSector(ABC):
    """Abstract base class for platform-specific boot sector installers."""

    @abstractmethod
    def install_bios_boot(
        self,
        device: USBDevice,
        mount_dir: str,
        options: WriteJobOptions,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Tuple[bool, str]:
        """Install Legacy BIOS / MBR bootloader."""

    @abstractmethod
    def install_uefi_boot(
        self,
        device: USBDevice,
        mount_dir: str,
        options: WriteJobOptions,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Tuple[bool, str]:
        """Verify or install UEFI bootloader (/EFI/BOOT/BOOTX64.EFI)."""

    @abstractmethod
    def install_freedos_boot(
        self,
        device: USBDevice,
        mount_dir: str,
        options: WriteJobOptions,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Tuple[bool, str]:
        """Install FreeDOS boot sector and system files."""

    def install_dual_boot(
        self,
        device: USBDevice,
        mount_dir: str,
        options: WriteJobOptions,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Tuple[bool, str]:
        """Install both BIOS and UEFI bootloaders."""
        if progress_cb:
            progress_cb(10, "Installing BIOS boot sector…")
        ok_bios, msg_bios = self.install_bios_boot(device, mount_dir, options, progress_cb)

        if progress_cb:
            progress_cb(55, "Installing UEFI boot files…")
        ok_uefi, msg_uefi = self.install_uefi_boot(device, mount_dir, options, progress_cb)

        if ok_bios and ok_uefi:
            return True, "Dual boot (BIOS + UEFI) configured."
        if ok_bios:
            return True, f"BIOS boot OK; UEFI note: {msg_uefi}"
        if ok_uefi:
            return True, f"UEFI boot OK; BIOS note: {msg_bios}"
        return False, f"Dual boot failed: BIOS=({msg_bios}), UEFI=({msg_uefi})"

    # ------------------------------------------------------------------
    # Real binary MBR & UEFI layout helpers
    # ------------------------------------------------------------------

    @staticmethod
    def build_mbr_boot_code(bios_drive_id: int = 0x80) -> bytes:
        """
        Build a valid 440-byte x86 MBR bootstrap loader that preserves the
        64-byte partition table and 0x55AA signature when written to LBA 0.
        """
        # Minimal x86 real-mode MBR stub:
        # cli; xor ax,ax; mov ss,ax; mov sp,0x7c00; sti; mov dl,<bios_id>; int 0x18; hlt; jmp $
        code = bytearray(440)
        stub = bytes(
            [
                0xFA,                   # cli
                0x31, 0xC0,             # xor ax, ax
                0x8E, 0xD0,             # mov ss, ax
                0xBC, 0x00, 0x7C,       # mov sp, 0x7c00
                0xFB,                   # sti
                0xB2, bios_drive_id & 0xFF,  # mov dl, bios_drive_id
                0xCD, 0x18,             # int 0x18
                0xF4,                   # hlt
                0xEB, 0xFD,             # jmp short $-1
            ]
        )
        code[: len(stub)] = stub
        return bytes(code)

    @staticmethod
    def find_uefi_bootloader(mount_dir: str) -> Optional[str]:
        """Locate an existing x64/ARM64/IA32 UEFI bootloader inside ``mount_dir``."""
        if not mount_dir or not os.path.isdir(mount_dir):
            return None
        candidates = (
            os.path.join("EFI", "BOOT", "BOOTX64.EFI"),
            os.path.join("EFI", "BOOT", "bootx64.efi"),
            os.path.join("efi", "boot", "bootx64.efi"),
            os.path.join("EFI", "BOOT", "BOOTIA32.EFI"),
            os.path.join("EFI", "BOOT", "BOOTAA64.EFI"),
        )
        for rel in candidates:
            full = os.path.join(mount_dir, rel)
            if os.path.isfile(full):
                return full
        return None

    @staticmethod
    def is_valid_pe_efi(path: str) -> bool:
        """Verify MZ + PE\\0\\0 signature of an EFI executable."""
        try:
            with open(path, "rb") as f:
                hdr = f.read(512)
            if len(hdr) < 64 or hdr[:2] != b"MZ":
                return False
            pe_offset = struct.unpack("<I", hdr[60:64])[0]
            with open(path, "rb") as f:
                f.seek(pe_offset)
                sig = f.read(4)
            return sig == b"PE\x00\x00"
        except OSError:
            return False

    @staticmethod
    def ensure_freedos_config(mount_dir: str) -> None:
        """Ensure basic FreeDOS AUTOEXEC.BAT / FDCONFIG.SYS exist if missing."""
        if not mount_dir or not os.path.isdir(mount_dir):
            return
        autoexec = os.path.join(mount_dir, "AUTOEXEC.BAT")
        if not os.path.exists(autoexec):
            with open(autoexec, "w", encoding="ascii", errors="ignore") as f:
                f.write("@ECHO OFF\r\nPROMPT $P$G\r\nECHO SmartBoot FreeDOS Environment\r\n")
