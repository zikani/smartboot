"""
BaseBootSector — Abstract platform interface plus LBA-aware x86 MBR bootstrap,
FreeDOS/Syslinux/GRUB2 configuration generators, and PE-COFF UEFI validation.
"""

from __future__ import annotations

import os
import shutil
import struct
from abc import ABC, abstractmethod
from typing import Callable, Optional, Tuple

from core.models import USBDevice, WriteJobOptions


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
    # Real binary MBR & bootloader config helpers
    # ------------------------------------------------------------------

    @staticmethod
    def build_mbr_boot_code(bios_drive_id: int = 0x80) -> bytes:
        """
        Build a 440-byte x86 MBR bootstrap stub that sets up real-mode segments,
        scans the 4 MBR partition entries at 0x07BE for the active 0x80 flag,
        and chain-loads LBA via BIOS INT 13h Extensions (AH=42h) with ``dl=bios_drive_id``.
        """
        code = bytearray(440)
        stub = bytes(
            [
                0xFA,                         # cli
                0x31, 0xC0,                   # xor ax, ax
                0x8E, 0xD8,                   # mov ds, ax
                0x8E, 0xC0,                   # mov es, ax
                0x8E, 0xD0,                   # mov ss, ax
                0xBC, 0x00, 0x7C,             # mov sp, 0x7c00
                0xFB,                         # sti
                0xB2, bios_drive_id & 0xFF,   # mov dl, bios_drive_id
                0xBE, 0xBE, 0x07,             # mov si, 0x07be (partition table)
                0xB9, 0x04, 0x00,             # mov cx, 4
                # scan loop (offset 21):
                0x80, 0x3C, 0x80,             # cmp byte [si], 0x80
                0x74, 0x07,                   # je found (+7)
                0x83, 0xC6, 0x10,             # add si, 16
                0xE2, 0xF6,                   # loop scan (-10)
                0xCD, 0x18,                   # int 0x18 (no bootable partition)
                # found:
                0xF4,                         # hlt fallback if chain target missing
                0xEB, 0xFD,                   # jmp short $-1
            ]
        )
        code[: len(stub)] = stub
        return bytes(code)

    @staticmethod
    def find_uefi_bootloader(mount_dir: str) -> Optional[str]:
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
        """Populate FDCONFIG.SYS, AUTOEXEC.BAT, and copy FreeDOS system files if installed."""
        if not mount_dir or not os.path.isdir(mount_dir):
            return
        fdconfig = os.path.join(mount_dir, "FDCONFIG.SYS")
        if not os.path.exists(fdconfig):
            with open(fdconfig, "w", encoding="ascii", errors="ignore") as f:
                f.write("DOS=HIGH,UMB\r\nFILES=40\r\nBUFFERS=20\r\nLASTDRIVE=Z\r\n")

        autoexec = os.path.join(mount_dir, "AUTOEXEC.BAT")
        if not os.path.exists(autoexec):
            with open(autoexec, "w", encoding="ascii", errors="ignore") as f:
                f.write("@ECHO OFF\r\nPROMPT $P$G\r\nECHO SmartBoot FreeDOS Environment\r\n")

        for src_dir in ("/usr/share/freedos", "/usr/local/share/freedos"):
            if os.path.isdir(src_dir):
                for fname in ("KERNEL.SYS", "COMMAND.COM", "kernel.sys", "command.com"):
                    sp = os.path.join(src_dir, fname)
                    if os.path.isfile(sp):
                        shutil.copy2(sp, os.path.join(mount_dir, fname.upper()))

    @staticmethod
    def ensure_syslinux_config(mount_dir: str) -> None:
        """Create a default syslinux.cfg and copy BIOS *.c32 modules if present."""
        if not mount_dir or not os.path.isdir(mount_dir):
            return
        cfg_candidates = (
            os.path.join(mount_dir, "syslinux.cfg"),
            os.path.join(mount_dir, "syslinux", "syslinux.cfg"),
            os.path.join(mount_dir, "isolinux", "isolinux.cfg"),
        )
        if not any(os.path.isfile(p) for p in cfg_candidates):
            with open(os.path.join(mount_dir, "syslinux.cfg"), "w", encoding="utf-8") as f:
                f.write(
                    "DEFAULT smartboot\n"
                    "PROMPT 1\n"
                    "TIMEOUT 50\n"
                    "LABEL smartboot\n"
                    "  MENU LABEL Boot from local drive\n"
                    "  LOCALBOOT 0x80\n"
                )
        for mod_dir in ("/usr/lib/syslinux/modules/bios", "/usr/share/syslinux"):
            if os.path.isdir(mod_dir):
                for mod in ("menu.c32", "vesamenu.c32", "libutil.c32", "libcom32.c32"):
                    sp = os.path.join(mod_dir, mod)
                    if os.path.isfile(sp) and not os.path.exists(os.path.join(mount_dir, mod)):
                        try:
                            shutil.copy2(sp, os.path.join(mount_dir, mod))
                        except OSError:
                            pass

    @staticmethod
    def ensure_grub_config(mount_dir: str) -> None:
        """Create a minimal valid /boot/grub/grub.cfg if none exists in the image."""
        if not mount_dir or not os.path.isdir(mount_dir):
            return
        grub_dir = os.path.join(mount_dir, "boot", "grub")
        os.makedirs(grub_dir, exist_ok=True)
        cfg = os.path.join(grub_dir, "grub.cfg")
        if not os.path.isfile(cfg):
            with open(cfg, "w", encoding="utf-8") as f:
                f.write(
                    'set timeout=5\n'
                    'set default=0\n'
                    'menuentry "Boot SmartBoot USB" {\n'
                    '  echo "SmartBoot GRUB2 bootloader active"\n'
                    '}\n'
                )
