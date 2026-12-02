"""Read an image and run the bootloader step.

The device itself is never opened. A later backend can replace ``_write_device``
without changing the window or the worker.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

from bootloader.installer import BootloaderInstaller
from imaging.iso import probe_image
from usb.devices import UsbDevice, format_size


class WriteCancelled(Exception):
    """The user cancelled the run."""


@dataclass(frozen=True)
class WriteRequest:
    image: Path
    device: UsbDevice
    scheme: str


class ImageWriter:
    def __init__(self, installer: BootloaderInstaller) -> None:
        self.installer = installer

    def run(self, request: WriteRequest, progress, log, cancel: threading.Event) -> None:
        _check_cancel(cancel)
        _refuse_system_disk(request.device)
        info = probe_image(request.image)
        log(f"Opened {info.path.name} ({format_size(info.size)}).")
        log(f"Detected {info.describe()}.")
        log(f"Target {request.device.label()}.")

        total = info.size
        read = 0
        last_percent = -1
        with request.image.open("rb") as handle:
            while True:
                _check_cancel(cancel)
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                read += len(chunk)
                percent = int(read * 90 / total)
                if percent != last_percent:
                    progress(percent)
                    last_percent = percent

        log("Image check finished. The USB drive was not modified.")
        _check_cancel(cancel)
        plan = self.installer.plan(info, request.scheme)
        self.installer.apply(plan, request.device, log)
        progress(100)


def _check_cancel(cancel: threading.Event) -> None:
    if cancel.is_set():
        raise WriteCancelled()


def _refuse_system_disk(device: UsbDevice) -> None:
    token = device.device_id.replace("\\", "/").lower()
    if token.endswith("physicaldrive0") or token in {"/dev/sda", "/dev/disk0"}:
        raise ValueError(f"Refusing the system disk: {device.device_id}")
