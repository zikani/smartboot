"""Windows boot sector installer (bootsect.exe, bcdboot.exe, diskpart)."""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Callable, Optional, Tuple

from core.boot_sector.base import BaseBootSector
from core.models import USBDevice, WriteJobOptions


class WindowsBootSector(BaseBootSector):
    """Installs Windows BIOS and UEFI boot sectors cleanly using mount_point."""

    def install_bios_boot(
        self,
        device: USBDevice,
        mount_dir: str,
        options: WriteJobOptions,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Tuple[bool, str]:
        drive_letter = (mount_dir or device.mount_point or "").rstrip("\\/")
        if not drive_letter:
            return False, "No drive letter available for bootsect."

        bootsect = shutil.which("bootsect") or shutil.which("bootsect.exe")
        if bootsect:
            r = subprocess.run(
                [bootsect, "/nt60", drive_letter, "/force", "/mbr"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if r.returncode == 0:
                return True, f"bootsect /nt60 {drive_letter} /mbr succeeded."
            return False, f"bootsect failed: {r.stderr.strip() or r.stdout.strip()}"

        return False, "bootsect.exe not found in PATH."

    def install_uefi_boot(
        self,
        device: USBDevice,
        mount_dir: str,
        options: WriteJobOptions,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Tuple[bool, str]:
        efi_bin = self.find_uefi_bootloader(mount_dir)
        if efi_bin and self.is_valid_pe_efi(efi_bin):
            return True, f"Valid UEFI bootloader present: {os.path.relpath(efi_bin, mount_dir)}"
        return False, "UEFI BOOTX64.EFI not found on target volume."

    def install_freedos_boot(
        self,
        device: USBDevice,
        mount_dir: str,
        options: WriteJobOptions,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Tuple[bool, str]:
        self.ensure_freedos_config(mount_dir)
        return self.install_bios_boot(device, mount_dir, options, progress_cb)
