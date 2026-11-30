"""Linux boot sector installer (Syslinux, GRUB2, MBR bootstrap, and UEFI ESP)."""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Callable, Optional, Tuple

from core.boot_sector.base import BaseBootSector
from core.models import BootSelection, USBDevice, WriteJobOptions
from utils.logger import default_logger as logger


class LinuxBootSector(BaseBootSector):
    """Installs BIOS (Syslinux/GRUB/MBR) and UEFI bootloaders on Linux."""

    def install_bios_boot(
        self,
        device: USBDevice,
        mount_dir: str,
        options: WriteJobOptions,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Tuple[bool, str]:
        dev_path = device.device_path
        part1 = f"{dev_path}p1" if dev_path[-1].isdigit() else f"{dev_path}1"

        # 1. Syslinux / extlinux if requested or isolinux/syslinux config exists
        if options.boot_selection == BootSelection.SYSLINUX or (
            mount_dir
            and (
                os.path.isdir(os.path.join(mount_dir, "isolinux"))
                or os.path.isdir(os.path.join(mount_dir, "syslinux"))
            )
        ):
            syslinux = shutil.which("syslinux")
            if syslinux and os.path.exists(part1):
                r = subprocess.run(
                    [syslinux, "--install", part1],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if r.returncode == 0:
                    self._write_syslinux_mbr(dev_path)
                    return True, "Syslinux BIOS boot sector installed."

        # 2. GRUB2 if requested or grub-install exists
        if options.boot_selection == BootSelection.GRUB2 or shutil.which("grub-install"):
            grub_inst = shutil.which("grub-install")
            if grub_inst and mount_dir and os.path.isdir(mount_dir):
                boot_dir = os.path.join(mount_dir, "boot")
                os.makedirs(boot_dir, exist_ok=True)
                r = subprocess.run(
                    [
                        grub_inst,
                        "--target=i386-pc",
                        f"--boot-directory={boot_dir}",
                        "--force",
                        dev_path,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if r.returncode == 0:
                    return True, "GRUB2 BIOS bootloader installed."

        # 3. Direct MBR bootstrap code write preserving partition table
        try:
            bios_id = int(options.format_options.rufus_mbr_bios_id, 16)
        except ValueError:
            bios_id = 0x80

        if os.path.exists(dev_path):
            try:
                mbr_code = self.build_mbr_boot_code(bios_id)
                with open(dev_path, "r+b") as f:
                    sector0 = bytearray(f.read(512))
                    if len(sector0) == 512:
                        sector0[:440] = mbr_code
                        sector0[510:512] = b"\x55\xaa"
                        f.seek(0)
                        f.write(sector0)
                        f.flush()
                        os.fsync(f.fileno())
                        return True, "MBR bootstrap code written."
            except OSError as exc:
                return False, f"Failed writing MBR boot sector: {exc}"

        return False, "No suitable BIOS bootloader tool available or device inaccessible."

    def _write_syslinux_mbr(self, dev_path: str) -> None:
        for candidate in (
            "/usr/lib/syslinux/mbr/mbr.bin",
            "/usr/share/syslinux/mbr.bin",
            "/usr/lib/SYSLINUX/mbr.bin",
        ):
            if os.path.isfile(candidate) and os.path.exists(dev_path):
                try:
                    with open(candidate, "rb") as src, open(dev_path, "r+b") as dst:
                        mbr = src.read(440)
                        dst.write(mbr)
                        dst.flush()
                        os.fsync(dst.fileno())
                    return
                except OSError as exc:
                    logger.debug(f"Could not write syslinux mbr.bin: {exc}")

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

        grub_inst = shutil.which("grub-install")
        if grub_inst and mount_dir and os.path.isdir(mount_dir):
            efi_dir = os.path.join(mount_dir, "EFI")
            boot_dir = os.path.join(mount_dir, "boot")
            os.makedirs(efi_dir, exist_ok=True)
            os.makedirs(boot_dir, exist_ok=True)
            r = subprocess.run(
                [
                    grub_inst,
                    "--target=x86_64-efi",
                    f"--efi-directory={mount_dir}",
                    f"--boot-directory={boot_dir}",
                    "--removable",
                    "--no-nvram",
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if r.returncode == 0:
                return True, "GRUB2 x86_64-efi removable bootloader installed."

        return False, "No valid UEFI EFI bootloader found in image or installed tools."

    def install_freedos_boot(
        self,
        device: USBDevice,
        mount_dir: str,
        options: WriteJobOptions,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Tuple[bool, str]:
        self.ensure_freedos_config(mount_dir)
        return self.install_bios_boot(device, mount_dir, options, progress_cb)
