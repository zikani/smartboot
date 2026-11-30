"""macOS boot sector installer (UEFI validation and bless)."""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Callable, Optional, Tuple

from core.boot_sector.base import BaseBootSector
from core.models import USBDevice, WriteJobOptions


class MacOSBootSector(BaseBootSector):
    """Installs BIOS and UEFI boot configuration on macOS."""

    def install_bios_boot(
        self,
        device: USBDevice,
        mount_dir: str,
        options: WriteJobOptions,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Tuple[bool, str]:
        if os.path.exists(device.device_path):
            try:
                bios_id = int(options.format_options.rufus_mbr_bios_id, 16)
            except ValueError:
                bios_id = 0x80
            try:
                mbr_code = self.build_mbr_boot_code(bios_id)
                with open(device.device_path, "r+b") as f:
                    sector0 = bytearray(f.read(512))
                    if len(sector0) == 512:
                        sector0[:440] = mbr_code
                        sector0[510:512] = b"\x55\xaa"
                        f.seek(0)
                        f.write(sector0)
                        f.flush()
                        os.fsync(f.fileno())
                        return True, "MBR boot sector written."
            except OSError as exc:
                return False, f"macOS MBR write failed: {exc}"
        return False, "Device inaccessible for MBR write."

    def install_uefi_boot(
        self,
        device: USBDevice,
        mount_dir: str,
        options: WriteJobOptions,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Tuple[bool, str]:
        efi_bin = self.find_uefi_bootloader(mount_dir)
        if not efi_bin:
            return False, "UEFI BOOTX64.EFI not found on volume."

        bless = shutil.which("bless")
        if bless and mount_dir and os.path.isdir(mount_dir):
            subprocess.run(
                [bless, "--folder", os.path.dirname(efi_bin), "--file", efi_bin],
                capture_output=True,
                timeout=20,
            )
        return True, f"UEFI bootloader verified: {os.path.relpath(efi_bin, mount_dir)}"

    def install_freedos_boot(
        self,
        device: USBDevice,
        mount_dir: str,
        options: WriteJobOptions,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Tuple[bool, str]:
        self.ensure_freedos_config(mount_dir)
        return self.install_bios_boot(device, mount_dir, options, progress_cb)
