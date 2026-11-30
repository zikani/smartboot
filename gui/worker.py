"""
Background QThread workers for non-blocking USB enumeration, ISO inspection,
streaming checksum computation, and bootable USB creation.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Callable, Optional

from PyQt5.QtCore import QThread, pyqtSignal

from core.boot_sector.manager import BootSectorManager
from core.disk_formatter import DiskFormatter
from core.image_writer import ImageWriter
from core.iso_manager import ISOManager
from core.models import BootSelection, USBDevice, WriteJobOptions, WriteMode
from core.usb_manager import USBManager
from utils.logger import default_logger as logger


class DeviceRefreshWorker(QThread):
    devices_loaded = pyqtSignal(list)
    error = pyqtSignal(str)

    def __init__(self, usb_manager: USBManager, include_usb_hdd: bool = False, parent=None):
        super().__init__(parent)
        self._usb_manager = usb_manager
        self._include_usb_hdd = include_usb_hdd

    def run(self) -> None:
        try:
            devices = self._usb_manager.get_devices(include_usb_hdd=self._include_usb_hdd)
            self.devices_loaded.emit(devices)
        except Exception as exc:
            self.error.emit(str(exc))


class IsoInspectWorker(QThread):
    iso_loaded = pyqtSignal(object)
    error = pyqtSignal(str)

    def __init__(self, iso_manager: ISOManager, path: str, parent=None):
        super().__init__(parent)
        self._iso_manager = iso_manager
        self._path = path

    def run(self) -> None:
        try:
            info = self._iso_manager.inspect_image(self._path)
            self.iso_loaded.emit(info)
        except Exception as exc:
            self.error.emit(str(exc))


class ChecksumWorker(QThread):
    progress = pyqtSignal(int, str)
    completed = pyqtSignal(object)
    error = pyqtSignal(str)

    def __init__(self, iso_manager: ISOManager, path: str, parent=None):
        super().__init__(parent)
        self._iso_manager = iso_manager
        self._path = path
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        try:
            result = self._iso_manager.compute_all_checksums(
                self._path,
                progress_cb=lambda pct, msg: self.progress.emit(pct, msg),
                cancel_flag=lambda: self._cancelled,
            )
            self.completed.emit(result)
        except InterruptedError as exc:
            self.error.emit(str(exc))
        except Exception as exc:
            self.error.emit(str(exc))


class CreationWorker(QThread):
    """Executes the full Rufus-equivalent USB creation pipeline."""

    progress = pyqtSignal(int, str)
    stage_changed = pyqtSignal(str)
    finished = pyqtSignal(bool, str)

    STAGES = ["Pre-flight", "Format", "Write Image", "Boot Sector", "Verify", "Done"]

    def __init__(
        self,
        formatter: DiskFormatter,
        writer: ImageWriter,
        boot_manager: BootSectorManager,
        device: USBDevice,
        options: WriteJobOptions,
        parent=None,
    ):
        super().__init__(parent)
        self._formatter = formatter
        self._writer = writer
        self._boot_manager = boot_manager
        self._device = device
        self._options = options
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True
        self._writer.cancel()

    def _scale_cb(self, lo: int, hi: int) -> Callable[[int, str], None]:
        span = hi - lo

        def cb(pct: int, msg: str) -> None:
            if not self._cancelled:
                self.progress.emit(lo + int(pct * span / 100), msg)

        return cb

    def run(self) -> None:
        mount_dir = ""
        created_tmp_mount = False
        try:
            self.stage_changed.emit("Pre-flight")
            self.progress.emit(2, "Validating target device and image…")

            if self._device.write_protected:
                self.finished.emit(False, "Target device is write-protected.")
                return

            if self._options.boot_selection == BootSelection.ISO_OR_IMAGE:
                if not self._options.iso_path or not os.path.isfile(self._options.iso_path):
                    self.finished.emit(False, "Selected ISO/image file does not exist.")
                    return
                iso_size = os.path.getsize(self._options.iso_path)
                if self._device.size_bytes and iso_size > self._device.size_bytes:
                    self.finished.emit(
                        False,
                        "Selected image is larger than the target USB drive capacity.",
                    )
                    return

            if self._cancelled:
                self.finished.emit(False, "Cancelled.")
                return

            # DD mode: optionally run bad-block check then write raw image directly
            if (
                self._options.boot_selection == BootSelection.ISO_OR_IMAGE
                and self._options.write_mode == WriteMode.DD
            ):
                if self._options.format_options.bad_block_check:
                    self.stage_changed.emit("Format")
                    rep = self._formatter.check_bad_blocks(
                        self._device.device_path,
                        passes=self._options.format_options.bad_block_passes,
                        progress_cb=self._scale_cb(5, 25),
                        cancel_flag=lambda: self._cancelled,
                    )
                    if not rep.passed:
                        self.finished.emit(False, rep.message)
                        return

                self.stage_changed.emit("Write Image")
                ok, msg = self._writer.write_dd_image(
                    self._options.iso_path,
                    self._device.device_path,
                    progress_cb=self._scale_cb(25, 95),
                    verify=self._options.verify_after_write,
                )
                if not ok:
                    self.finished.emit(False, msg)
                    return
                self.stage_changed.emit("Done")
                self.progress.emit(100, "READY")
                self.finished.emit(True, "DD image written successfully.")
                return

            # ISO / FreeDOS / Non-bootable / Syslinux / GRUB2 mode
            self.stage_changed.emit("Format")
            self.progress.emit(5, "Partitioning and formatting device…")
            ok, mount_dir, err = self._formatter.format_disk(
                self._device,
                self._options.format_options,
                persistent_size_mb=self._options.persistent_size_mb,
                progress_cb=self._scale_cb(5, 35),
                cancel_flag=lambda: self._cancelled,
            )
            if not ok:
                self.finished.emit(False, err or "Formatting failed.")
                return
            created_tmp_mount = bool(mount_dir and mount_dir.startswith("/tmp"))

            if self._cancelled:
                self.finished.emit(False, "Cancelled after formatting.")
                return

            if self._options.boot_selection == BootSelection.ISO_OR_IMAGE:
                self.stage_changed.emit("Write Image")
                self.progress.emit(35, "Extracting image files to USB drive…")
                ok, msg = self._writer.write_iso_files(
                    self._options.iso_path,
                    mount_dir,
                    progress_cb=self._scale_cb(35, 80),
                    windows_customize=self._options.windows_customize,
                )
                if not ok:
                    self.finished.emit(False, msg)
                    return

            if self._cancelled:
                self.finished.emit(False, "Cancelled before boot sector setup.")
                return

            self.stage_changed.emit("Boot Sector")
            self.progress.emit(80, "Installing bootloader…")
            ok, boot_msg = self._boot_manager.write_boot_sector(
                self._device,
                mount_dir,
                self._options,
                progress_cb=self._scale_cb(80, 92),
            )
            if not ok:
                self.finished.emit(False, f"Bootloader step failed: {boot_msg}")
                return

            if self._options.verify_after_write and mount_dir and os.path.isdir(mount_dir):
                self.stage_changed.emit("Verify")
                self.progress.emit(92, "Verifying written files…")
                bad = self._spot_verify(mount_dir)
                if bad > 0:
                    self.finished.emit(False, f"Verification found {bad} unreadable file(s).")
                    return

            self.stage_changed.emit("Done")
            self.progress.emit(100, "Creation complete.")
            self.finished.emit(True, "Bootable USB drive created successfully.")
        except Exception as exc:
            logger.exception(f"CreationWorker error: {exc}")
            self.finished.emit(False, f"Unexpected error: {exc}")
        finally:
            if created_tmp_mount and mount_dir and os.path.isdir(mount_dir):
                try:
                    subprocess.run(["sync"], capture_output=True, timeout=15)
                    subprocess.run(["umount", mount_dir], capture_output=True, timeout=15)
                    shutil.rmtree(mount_dir, ignore_errors=True)
                except Exception:
                    pass

    @staticmethod
    def _spot_verify(root_dir: str) -> int:
        errors = 0
        for root, _, files in os.walk(root_dir):
            for fname in files:
                fpath = os.path.join(root, fname)
                try:
                    with open(fpath, "rb") as f:
                        f.read(4096)
                except OSError:
                    errors += 1
        return errors
