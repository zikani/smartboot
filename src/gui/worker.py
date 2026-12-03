"""Background threads for device scans, image probing, checksums, and writes."""

from __future__ import annotations

import threading
from pathlib import Path

from PyQt6.QtCore import QThread, pyqtSignal

from imaging.downloader import download_image_file
from imaging.iso import compute_checksums, probe_image
from imaging.writer import ImageWriter, WriteCancelled, WriteRequest
from usb.devices import UsbQueryError, list_usb_devices


class DeviceScanThread(QThread):
    devices_ready = pyqtSignal(object)
    scan_failed = pyqtSignal(str)

    def __init__(self, parent=None, include_usb_hdd: bool = False) -> None:
        super().__init__(parent)
        self._include_usb_hdd = include_usb_hdd

    def run(self) -> None:
        try:
            self.devices_ready.emit(list_usb_devices(include_usb_hdd=self._include_usb_hdd))
        except UsbQueryError as exc:
            self.scan_failed.emit(str(exc))
        except Exception as exc:
            self.scan_failed.emit(str(exc))


class IsoProbeThread(QThread):
    probed = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, path: Path, parent=None) -> None:
        super().__init__(parent)
        self._path = path

    def run(self) -> None:
        try:
            self.probed.emit(probe_image(self._path))
        except Exception as exc:
            self.failed.emit(str(exc))


class ChecksumThread(QThread):
    progress = pyqtSignal(int, str)
    completed = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, path: Path, parent=None) -> None:
        super().__init__(parent)
        self._path = path
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        try:
            result = compute_checksums(
                self._path,
                progress_cb=self.progress.emit,
                cancel_check=self._cancel.is_set,
            )
            self.completed.emit(result)
        except InterruptedError:
            self.failed.emit("Cancelled.")
        except Exception as exc:
            self.failed.emit(str(exc))


class WriteThread(QThread):
    progress = pyqtSignal(int)
    message = pyqtSignal(str)
    finished_with = pyqtSignal(bool, str)

    def __init__(
        self,
        writer: ImageWriter,
        request: WriteRequest,
        cancel: threading.Event,
        parent=None,
    ) -> None:
        super().__init__(parent)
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
            self.finished_with.emit(True, "Finished.")


class DownloadThread(QThread):
    progress = pyqtSignal(object, object)
    completed = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, url: str, dest_path: Path, parent=None) -> None:
        super().__init__(parent)
        self._url = url
        self._dest_path = dest_path
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        try:
            saved = download_image_file(
                self._url,
                self._dest_path,
                progress_cb=self.progress.emit,
                cancel_check=self._cancel.is_set,
            )
            self.completed.emit(saved)
        except InterruptedError:
            self.failed.emit("Download cancelled.")
        except Exception as exc:
            self.failed.emit(str(exc))

