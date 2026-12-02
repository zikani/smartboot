"""Background threads for device scans and the write pipeline."""

from __future__ import annotations

import threading

from PyQt6.QtCore import QThread, pyqtSignal

from imaging.writer import ImageWriter, WriteCancelled, WriteRequest
from usb.devices import UsbQueryError, list_usb_devices


class DeviceScanThread(QThread):
    devices_ready = pyqtSignal(object)
    scan_failed = pyqtSignal(str)

    def run(self) -> None:
        try:
            self.devices_ready.emit(list_usb_devices())
        except UsbQueryError as exc:
            self.scan_failed.emit(str(exc))
        except Exception as exc:
            self.scan_failed.emit(str(exc))


class WriteThread(QThread):
    progress = pyqtSignal(int)
    message = pyqtSignal(str)
    finished_with = pyqtSignal(bool, str)

    def __init__(self, writer: ImageWriter, request: WriteRequest, cancel: threading.Event) -> None:
        super().__init__()
        self._writer = writer
        self._request = request
        self._cancel = cancel

    def run(self) -> None:
        try:
            self._writer.run(
                self._request,
                self.progress.emit,
                self.message.emit,
                self._cancel,
            )
        except WriteCancelled:
            self.finished_with.emit(False, "Cancelled.")
        except Exception as exc:
            self.finished_with.emit(False, str(exc))
        else:
            self.finished_with.emit(True, "Finished. No data was written to the USB drive.")
