"""Unified BootSectorManager delegating to the host OS backend."""

from __future__ import annotations

import platform
from typing import Callable, Optional, Tuple

from core.boot_sector.base import BaseBootSector
from core.boot_sector.linux import LinuxBootSector
from core.boot_sector.macos import MacOSBootSector
from core.boot_sector.windows import WindowsBootSector
from core.models import BootSelection, TargetSystem, USBDevice, WriteJobOptions
from utils.logger import default_logger as logger


class BootSectorManager:
    """Selects the right OS boot sector installer and dispatches target boot modes."""

    def __init__(self, system_override: Optional[str] = None) -> None:
        self.system = system_override or platform.system()
        self._impl: BaseBootSector = self._create_impl(self.system)

    @staticmethod
    def _create_impl(system: str) -> BaseBootSector:
        if system == "Windows":
            return WindowsBootSector()
        if system == "Darwin":
            return MacOSBootSector()
        return LinuxBootSector()

    def write_boot_sector(
        self,
        device: USBDevice,
        mount_dir: str,
        options: WriteJobOptions,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Tuple[bool, str]:
        if options.boot_selection == BootSelection.NON_BOOTABLE:
            if progress_cb:
                progress_cb(100, "Non-bootable media selected; skipping boot sector.")
            return True, "Non-bootable media; no bootloader installed."

        if options.boot_selection == BootSelection.FREEDOS:
            logger.info("BootSectorManager: installing FreeDOS boot sector")
            return self._impl.install_freedos_boot(device, mount_dir, options, progress_cb)

        target = options.format_options.target_system
        logger.info(f"BootSectorManager: installing {target.value} via {type(self._impl).__name__}")

        if target == TargetSystem.UEFI:
            return self._impl.install_uefi_boot(device, mount_dir, options, progress_cb)
        if target == TargetSystem.DUAL:
            return self._impl.install_dual_boot(device, mount_dir, options, progress_cb)
        return self._impl.install_bios_boot(device, mount_dir, options, progress_cb)
