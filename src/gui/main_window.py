"""Main window for selecting an image and a USB drive."""

from __future__ import annotations

import threading
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bootloader.installer import BootloaderInstaller
from gui.worker import DeviceScanThread, WriteThread
from imaging.writer import ImageWriter, WriteRequest
from usb.devices import UsbDevice

_STYLE = """
QWidget { background: #f3f4f6; color: #1f2430; font-size: 13px; }
QLabel { background: transparent; }
QLabel#title { font-size: 22px; font-weight: 600; }
QLabel#subtitle { color: #5c6573; }
QLineEdit, QComboBox, QPlainTextEdit {
    background: #ffffff;
    border: 1px solid #cfd3dc;
    border-radius: 4px;
    padding: 6px;
    selection-background-color: #0b6e4f;
}
QPushButton {
    background: #0b6e4f;
    color: white;
    border: none;
    border-radius: 4px;
    padding: 8px 16px;
}
QPushButton#secondary {
    background: #ffffff;
    color: #1f2430;
    border: 1px solid #cfd3dc;
}
QPushButton:disabled { background: #e3e5ea; color: #8b909a; }
QProgressBar {
    border: 1px solid #cfd3dc;
    border-radius: 4px;
    background: #ffffff;
    text-align: center;
    min-height: 18px;
}
QProgressBar::chunk { background: #0b6e4f; }
QPlainTextEdit { font-family: Consolas, "Cascadia Mono", monospace; }
"""


class MainWindow(QMainWindow):
    def __init__(self, app_root: Path) -> None:
        super().__init__()
        self.app_root = app_root
        self._writer = ImageWriter(BootloaderInstaller(app_root))
        self._cancel = threading.Event()
        self._scan_thread: DeviceScanThread | None = None
        self._write_thread: WriteThread | None = None
        self._devices: list[UsbDevice] = []

        self.setWindowTitle("SmartBoot")
        self.setMinimumSize(720, 520)
        self.setStyleSheet(_STYLE)
        self._build()
        self.statusBar().showMessage("Ready")
        self.refresh_devices()

    def _build(self) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(10)

        title = QLabel("SmartBoot")
        title.setObjectName("title")
        subtitle = QLabel("Create a bootable USB drive. The bootloader is selected automatically.")
        subtitle.setObjectName("subtitle")
        subtitle.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(subtitle)

        layout.addWidget(QLabel("Image"))
        image_row = QHBoxLayout()
        self.image_edit = QLineEdit()
        self.image_edit.setPlaceholderText("Select an ISO or IMG file")
        browse = QPushButton("Browse")
        browse.setObjectName("secondary")
        browse.clicked.connect(self.browse_image)
        image_row.addWidget(self.image_edit)
        image_row.addWidget(browse)
        layout.addLayout(image_row)
        self.browse_button = browse

        layout.addWidget(QLabel("USB drive"))
        device_row = QHBoxLayout()
        self.device_combo = QComboBox()
        refresh = QPushButton("Refresh")
        refresh.setObjectName("secondary")
        refresh.clicked.connect(self.refresh_devices)
        device_row.addWidget(self.device_combo, 1)
        device_row.addWidget(refresh)
        layout.addLayout(device_row)
        self.refresh_button = refresh

        layout.addWidget(QLabel("Partition scheme"))
        self.scheme_combo = QComboBox()
        self.scheme_combo.addItem("Automatic", "auto")
        self.scheme_combo.addItem("MBR (BIOS)", "mbr")
        self.scheme_combo.addItem("GPT (UEFI)", "gpt")
        layout.addWidget(self.scheme_combo)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        layout.addWidget(self.progress)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setPlaceholderText("Progress details appear here.")
        layout.addWidget(self.log, 1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.start_button = QPushButton("Start")
        self.start_button.clicked.connect(self.start)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("secondary")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.start_button)
        layout.addLayout(buttons)

    def browse_image(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select image",
            str(Path.home()),
            "Disk images (*.iso *.img *.dd);;All files (*.*)",
        )
        if path:
            self.image_edit.setText(path)

    def refresh_devices(self) -> None:
        if self._scan_thread and self._scan_thread.isRunning():
            return
        self.refresh_button.setEnabled(False)
        self.statusBar().showMessage("Looking for USB drives…")
        thread = DeviceScanThread(self)
        thread.devices_ready.connect(self._show_devices)
        thread.scan_failed.connect(self._show_scan_error)
        thread.finished.connect(lambda: self.refresh_button.setEnabled(not self._write_running()))
        self._scan_thread = thread
        thread.start()

    def _show_devices(self, devices: list[UsbDevice]) -> None:
        self._devices = list(devices)
        self.device_combo.clear()
        if not self._devices:
            self.device_combo.addItem("No USB drive detected", None)
            self.statusBar().showMessage("No USB drive detected")
            return
        for device in self._devices:
            self.device_combo.addItem(device.label(), device.device_id)
        self.statusBar().showMessage(f"{len(self._devices)} USB drive(s) found")

    def _show_scan_error(self, message: str) -> None:
        self._devices = []
        self.device_combo.clear()
        self.device_combo.addItem("USB scan failed", None)
        self._append(message)
        self.statusBar().showMessage("USB scan failed")

    def start(self) -> None:
        image = Path(self.image_edit.text().strip())
        device = self._selected_device()
        if not self.image_edit.text().strip():
            self._warn("Choose an image file.")
            return
        if not image.is_file():
            self._warn("The image file does not exist.")
            return
        if device is None:
            self._warn("Choose a USB drive.")
            return
        answer = QMessageBox.question(
            self,
            "Erase USB drive",
            f"{device.label()} will be the target when writing is enabled.\n\n"
            "This boilerplate only rehearses the steps and does not write to the drive.\n\n"
            "Continue?",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        self._cancel.clear()
        self.progress.setValue(0)
        self._set_busy(True)
        self.statusBar().showMessage("Working")
        request = WriteRequest(image, device, str(self.scheme_combo.currentData()))
        thread = WriteThread(self._writer, request, self._cancel, self)
        thread.progress.connect(self.progress.setValue)
        thread.message.connect(self._append)
        thread.finished_with.connect(self._finish)
        self._write_thread = thread
        thread.start()

    def cancel(self) -> None:
        self._cancel.set()
        self.cancel_button.setEnabled(False)
        self.statusBar().showMessage("Cancelling…")

    def _finish(self, ok: bool, message: str) -> None:
        self._set_busy(False)
        self._append(message)
        self.statusBar().showMessage(message)
        if ok:
            self.progress.setValue(100)

    def _selected_device(self) -> UsbDevice | None:
        device_id = self.device_combo.currentData()
        for device in self._devices:
            if device.device_id == device_id:
                return device
        return None

    def _set_busy(self, busy: bool) -> None:
        self.start_button.setEnabled(not busy)
        self.cancel_button.setEnabled(busy)
        self.browse_button.setEnabled(not busy)
        self.refresh_button.setEnabled(not busy)
        self.image_edit.setEnabled(not busy)
        self.device_combo.setEnabled(not busy)
        self.scheme_combo.setEnabled(not busy)

    def _write_running(self) -> bool:
        return self._write_thread is not None and self._write_thread.isRunning()

    def _append(self, message: str) -> None:
        self.log.appendPlainText(message)

    def _warn(self, message: str) -> None:
        QMessageBox.warning(self, "SmartBoot", message)

    def closeEvent(self, event) -> None:
        self._cancel.set()
        for thread in (self._scan_thread, self._write_thread):
            if thread is not None and thread.isRunning():
                thread.wait(3000)
        super().closeEvent(event)


def run(app_root: Path) -> int:
    app = QApplication([])
    app.setApplicationName("SmartBoot")
    app.setStyle("Fusion")
    window = MainWindow(app_root)
    window.show()
    return app.exec()
