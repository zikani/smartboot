"""Write a disk image to a USB device.

Strategy "raw" streams the image byte-for-byte to the device, which works for
hybrid ISO images and pre-built .img/.dd files that already contain their own
partition table and bootloader.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

from bootloader.installer import BootloaderInstaller
from imaging.device import CHUNK_SIZE, open_device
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
        if request.device.size and info.size > request.device.size:
            raise ValueError(
                f"Image ({format_size(info.size)}) is larger than the "
                f"USB drive ({format_size(request.device.size)})."
            )

        backend = open_device(request.device)
        try:
            backend.seek(0)
            log("Writing image to the USB drive…")
            written = 0
            last_percent = -1
            with request.image.open("rb") as source:
                while True:
                    _check_cancel(cancel)
                    chunk = source.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    backend.write(chunk)
                    written += len(chunk)
                    percent = min(100, int(written * 100 / info.size))
                    if percent != last_percent:
                        progress(percent)
                        last_percent = percent
            backend.flush()
        finally:
            backend.close()

        log("Image written. The bootloader is embedded in the image.")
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
