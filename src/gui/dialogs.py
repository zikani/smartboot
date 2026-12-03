"""Supporting dialogs for SmartBoot:
- ChecksumDialog (MD5, SHA1, SHA256, SHA512 + expected hash verification)
- WriteModeDialog (ISOHybrid prompt: ISO Image mode vs DD Image mode)
- WindowsExperienceDialog (Windows 11/10 autounattend customizations)
- DownloadIsoDialog (Streaming HTTP/HTTPS OS image downloader)
- LogDialog (Separate live log window with Save, Copy, Clear)
- SettingsDialog (Theme and advanced panels behavior)
- AboutDialog
"""

from __future__ import annotations

import platform
import sys
from pathlib import Path
from typing import Optional

from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
)

from gui.icons import get_icon
from gui.worker import ChecksumThread, DownloadThread
from imaging.downloader import OFFICIAL_ISO_CATALOG
from imaging.iso import ChecksumResult
from imaging.writer import WindowsCustomizeOptions
from usb.devices import format_size


class ChecksumDialog(QDialog):
    """SmartBoot Checksums window computing MD5, SHA1, SHA256, and SHA512."""

    def __init__(self, image_path: Path, parent=None, loc: Optional[dict[str, str]] = None) -> None:
        super().__init__(parent)
        L = loc or {}
        self.setWindowTitle(L.get("dlg_checksums_title", "Checksums"))
        self.setMinimumWidth(540)
        self._path = image_path
        self._thread: Optional[ChecksumThread] = None

        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        file_lbl = QLabel(f"<b>File:</b> {image_path.name}")
        file_lbl.setWordWrap(True)
        layout.addWidget(file_lbl)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        layout.addWidget(self._progress)

        self._status = QLabel("Computing MD5, SHA1, SHA256, SHA512…")
        layout.addWidget(self._status)

        form = QFormLayout()
        form.setSpacing(6)
        self._fields: dict[str, QLineEdit] = {}
        mono = QFont("Monospace", 9)
        mono.setStyleHint(QFont.StyleHint.TypeWriter)

        for algo in ("MD5", "SHA1", "SHA256", "SHA512"):
            row = QHBoxLayout()
            edit = QLineEdit()
            edit.setReadOnly(True)
            edit.setFont(mono)
            copy_btn = QPushButton(L.get("dlg_copy", "Copy"))
            copy_btn.setFixedWidth(72)
            copy_btn.clicked.connect(lambda _, e=edit: self._copy(e.text()))
            row.addWidget(edit)
            row.addWidget(copy_btn)
            form.addRow(f"{algo}:", row)
            self._fields[algo] = edit

        layout.addLayout(form)

        verify_box = QGroupBox(L.get("dlg_checksums_verify", "Verify against expected checksum"))
        v_layout = QVBoxLayout(verify_box)
        self._expected = QLineEdit()
        self._expected.setFont(mono)
        self._expected.setPlaceholderText("MD5 / SHA1 / SHA256 / SHA512…")
        self._expected.textChanged.connect(self._check_match)
        self._match_lbl = QLabel("")
        v_layout.addWidget(self._expected)
        v_layout.addWidget(self._match_lbl)
        layout.addWidget(verify_box)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

        self._start()

    def _start(self) -> None:
        self._thread = ChecksumThread(self._path, self)
        self._thread.progress.connect(self._on_progress)
        self._thread.completed.connect(self._on_done)
        self._thread.failed.connect(self._on_fail)
        self._thread.start()

    def _on_progress(self, pct: int, msg: str) -> None:
        self._progress.setValue(pct)
        self._status.setText(msg)

    def _on_done(self, res: ChecksumResult) -> None:
        self._progress.setValue(100)
        self._status.setText(f"Computed in {res.elapsed_seconds:.2f} s")
        self._fields["MD5"].setText(res.md5)
        self._fields["SHA1"].setText(res.sha1)
        self._fields["SHA256"].setText(res.sha256)
        self._fields["SHA512"].setText(res.sha512)
        self._check_match()

    def _on_fail(self, msg: str) -> None:
        self._status.setText(f"Error: {msg}")

    def _check_match(self) -> None:
        expected = self._expected.text().strip().lower()
        if not expected:
            self._match_lbl.setText("")
            return
        computed = {k: e.text().strip().lower() for k, e in self._fields.items() if e.text().strip()}
        if not computed:
            self._match_lbl.setText("Waiting for hash computation…")
            return
        for algo, digest in computed.items():
            if digest == expected:
                self._match_lbl.setText(
                    f"<span style='color:#15803d;font-weight:bold;'>✓ Matches {algo}</span>"
                )
                return
        self._match_lbl.setText(
            "<span style='color:#b91c1c;font-weight:bold;'>✗ Does not match any computed hash</span>"
        )

    @staticmethod
    def _copy(text: str) -> None:
        if text:
            QApplication.clipboard().setText(text)

    def closeEvent(self, event) -> None:
        if self._thread and self._thread.isRunning():
            self._thread.cancel()
            self._thread.wait(2000)
        super().closeEvent(event)


class WriteModeDialog(QDialog):
    """ISOHybrid prompt: ISO Image mode vs DD Image mode."""

    def __init__(self, iso_name: str, parent=None, loc: Optional[dict[str, str]] = None) -> None:
        super().__init__(parent)
        L = loc or {}
        self.setWindowTitle(L.get("dlg_writemode_title", "ISOHybrid image detected"))
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)
        intro = QLabel(
            f"The image you have selected is an <b>ISOHybrid</b> image (<b>{iso_name}</b>). "
            "This means it can be written either in ISO Image (file copy) mode or in "
            "DD Image (disk image) mode.<br><br>"
            "SmartBoot recommends using ISO Image mode, so that you always have full "
            "access to the drive after writing it.<br><br>"
            "Please select the mode that you want to use to write this image:"
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self._iso_rb = QRadioButton("Write in ISO Image mode (Recommended)")
        self._dd_rb = QRadioButton("Write in DD Image mode")
        self._iso_rb.setChecked(True)
        layout.addWidget(self._iso_rb)
        layout.addWidget(self._dd_rb)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def selected_mode(self) -> str:
        return "dd" if self._dd_rb.isChecked() else "iso"


class WindowsExperienceDialog(QDialog):
    """SmartBoot Windows User Experience (WUE) customization dialog."""

    def __init__(self, parent=None, loc: Optional[dict[str, str]] = None) -> None:
        super().__init__(parent)
        L = loc or {}
        self.setWindowTitle(L.get("dlg_wue_title", "Windows User Experience"))
        self.setMinimumWidth(440)

        layout = QVBoxLayout(self)
        intro = QLabel(L.get("dlg_wue_intro", "Customize your Windows installation:"))
        layout.addWidget(intro)

        self._bypass_tpm = QCheckBox(L.get("dlg_wue_tpm", "Remove requirement for 4GB+ RAM, Secure Boot and TPM 2.0"))
        self._bypass_msa = QCheckBox(L.get("dlg_wue_msa", "Remove requirement for an online Microsoft account"))
        self._create_local = QCheckBox(L.get("dlg_wue_local", "Create a local account with username:"))
        self._user_edit = QLineEdit()
        self._user_edit.setPlaceholderText("Admin")
        self._user_edit.setEnabled(False)
        self._create_local.toggled.connect(self._user_edit.setEnabled)

        self._disable_telemetry = QCheckBox(L.get("dlg_wue_telemetry", "Disable data collection (Skip privacy questions)"))
        self._disable_bitlocker = QCheckBox(L.get("dlg_wue_bitlocker", "Disable BitLocker automatic device encryption"))
        self._same_region = QCheckBox(L.get("dlg_wue_region", "Set a regional option to the same values as this user's"))

        layout.addWidget(self._bypass_tpm)
        layout.addWidget(self._bypass_msa)

        user_row = QHBoxLayout()
        user_row.addWidget(self._create_local)
        user_row.addWidget(self._user_edit)
        layout.addLayout(user_row)

        layout.addWidget(self._disable_telemetry)
        layout.addWidget(self._disable_bitlocker)
        layout.addWidget(self._same_region)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def get_options(self) -> WindowsCustomizeOptions:
        enabled = any(
            [
                self._bypass_tpm.isChecked(),
                self._bypass_msa.isChecked(),
                self._create_local.isChecked(),
                self._disable_telemetry.isChecked(),
                self._disable_bitlocker.isChecked(),
                self._same_region.isChecked(),
            ]
        )
        return WindowsCustomizeOptions(
            enabled=enabled,
            bypass_tpm_ram_secureboot=self._bypass_tpm.isChecked(),
            bypass_online_account=self._bypass_msa.isChecked(),
            disable_data_collection=self._disable_telemetry.isChecked(),
            disable_bitlocker=self._disable_bitlocker.isChecked(),
            create_local_account=self._create_local.isChecked(),
            local_username=self._user_edit.text().strip(),
            same_region=self._same_region.isChecked(),
        )


class DownloadIsoDialog(QDialog):
    """Streaming HTTP/HTTPS official OS/utility image downloader dialog."""

    def __init__(self, download_dir: Optional[Path] = None, parent=None, loc: Optional[dict[str, str]] = None) -> None:
        super().__init__(parent)
        L = loc or {}
        self.setWindowTitle(L.get("dlg_download_title", "Download ISO Image"))
        self.setMinimumWidth(520)
        self._dir = download_dir or (Path.home() / "Downloads")
        self._thread: Optional[DownloadThread] = None
        self.downloaded_path: Optional[Path] = None

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self._catalog_combo = QComboBox()
        for item in OFFICIAL_ISO_CATALOG:
            self._catalog_combo.addItem(item.display_label(), item)
        self._catalog_combo.addItem("Custom HTTPS/HTTP URL…", None)
        self._catalog_combo.currentIndexChanged.connect(self._on_catalog_changed)
        form.addRow("Image:", self._catalog_combo)

        self._url_edit = QLineEdit()
        self._url_edit.setPlaceholderText("https://...")
        form.addRow("URL:", self._url_edit)

        dest_row = QHBoxLayout()
        self._dest_edit = QLineEdit()
        browse_btn = QPushButton("Browse…")
        browse_btn.clicked.connect(self._browse_dest)
        dest_row.addWidget(self._dest_edit, 1)
        dest_row.addWidget(browse_btn)
        form.addRow("Save to:", dest_row)
        layout.addLayout(form)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        layout.addWidget(self._progress)

        self._status = QLabel("Ready to download.")
        layout.addWidget(self._status)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self._start_btn = QPushButton("Download")
        self._start_btn.clicked.connect(self._start_download)
        self._close_btn = QPushButton(L.get("close", "Close"))
        self._close_btn.clicked.connect(self._on_cancel_or_close)
        btn_row.addWidget(self._start_btn)
        btn_row.addWidget(self._close_btn)
        layout.addLayout(btn_row)

        self._on_catalog_changed()

    def _on_catalog_changed(self) -> None:
        item = self._catalog_combo.currentData()
        if item is not None:
            self._url_edit.setText(item.url)
            self._url_edit.setReadOnly(True)
            self._dest_edit.setText(str(self._dir / item.filename))
        else:
            self._url_edit.setReadOnly(False)
            self._url_edit.clear()
            if not self._dest_edit.text().strip():
                self._dest_edit.setText(str(self._dir / "downloaded.iso"))

    def _browse_dest(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save downloaded image",
            self._dest_edit.text() or str(self._dir / "image.iso"),
            "Disk images (*.iso *.img *.zip *.gz *.xz *.zst *.vhd);;All files (*.*)",
        )
        if path:
            self._dest_edit.setText(path)

    def _start_download(self) -> None:
        url = self._url_edit.text().strip()
        dest = Path(self._dest_edit.text().strip())
        if not url.lower().startswith(("http://", "https://")):
            QMessageBox.warning(self, "Download ISO", "Please enter a valid HTTP or HTTPS URL.")
            return
        if not str(dest):
            QMessageBox.warning(self, "Download ISO", "Please specify a destination file path.")
            return
        self._start_btn.setEnabled(False)
        self._close_btn.setText("Cancel")
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._status.setText("Connecting…")
        self._thread = DownloadThread(url, dest, self)
        self._thread.progress.connect(self._on_progress)
        self._thread.completed.connect(self._on_completed)
        self._thread.failed.connect(self._on_failed)
        self._thread.start()

    def _on_progress(self, downloaded: int, total: int) -> None:
        if total > 0:
            self._progress.setRange(0, 100)
            pct = min(100, int(downloaded * 100 / total))
            self._progress.setValue(pct)
            self._status.setText(f"Downloading… {pct}% ({format_size(downloaded)} / {format_size(total)})")
        else:
            self._progress.setRange(0, 0)
            self._status.setText(f"Downloading… {format_size(downloaded)}")

    def _on_completed(self, saved_path: Path) -> None:
        self.downloaded_path = saved_path
        self._progress.setRange(0, 100)
        self._progress.setValue(100)
        self._status.setText(f"Downloaded: {saved_path.name}")
        self._start_btn.setEnabled(True)
        self._close_btn.setText("Close")
        self.accept()

    def _on_failed(self, msg: str) -> None:
        self._progress.setRange(0, 100)
        self._status.setText(f"Error: {msg}")
        self._start_btn.setEnabled(True)
        self._close_btn.setText("Close")

    def _on_cancel_or_close(self) -> None:
        if self._thread and self._thread.isRunning():
            self._thread.cancel()
            self._status.setText("Cancelling…")
        else:
            self.reject()

    def closeEvent(self, event) -> None:
        if self._thread and self._thread.isRunning():
            self._thread.cancel()
            self._thread.wait(2000)
        super().closeEvent(event)


class LogDialog(QDialog):
    """Dedicated SmartBoot Live Log window (Save, Copy, Clear, Close)."""

    def __init__(self, parent=None, loc: Optional[dict[str, str]] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Log")
        self.resize(600, 380)

        layout = QVBoxLayout(self)
        self._edit = QPlainTextEdit()
        self._edit.setReadOnly(True)
        mono = QFont("Monospace", 9)
        mono.setStyleHint(QFont.StyleHint.TypeWriter)
        self._edit.setFont(mono)
        layout.addWidget(self._edit)

        row = QHBoxLayout()
        self._save_btn = QPushButton("Save")
        self._save_btn.clicked.connect(self._save)
        self._copy_btn = QPushButton("Copy")
        self._copy_btn.clicked.connect(lambda: QApplication.clipboard().setText(self._edit.toPlainText()))
        self._clear_btn = QPushButton("Clear")
        self._clear_btn.clicked.connect(self._edit.clear)
        self._close_btn = QPushButton("Close")
        self._close_btn.clicked.connect(self.hide)

        row.addWidget(self._save_btn)
        row.addWidget(self._copy_btn)
        row.addWidget(self._clear_btn)
        row.addStretch()
        row.addWidget(self._close_btn)
        layout.addLayout(row)
        if loc:
            self.apply_localization(loc)

    def apply_localization(self, loc: dict[str, str]) -> None:
        if not loc:
            return
        self.setWindowTitle(loc.get("dlg_log_title", "Log"))
        self._save_btn.setText(loc.get("dlg_log_save", "Save"))
        self._copy_btn.setText(loc.get("dlg_copy", "Copy"))
        self._clear_btn.setText(loc.get("dlg_log_clear", "Clear"))
        self._close_btn.setText(loc.get("close", "Close"))

    def append_line(self, text: str) -> None:
        self._edit.appendPlainText(text)

    def _save(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Log", "smartboot.log", "Log files (*.log *.txt)"
        )
        if path:
            try:
                Path(path).write_text(self._edit.toPlainText(), encoding="utf-8")
            except OSError as exc:
                QMessageBox.warning(self, "Save Error", str(exc))


class SettingsDialog(QDialog):
    """SmartBoot Application Settings dialog."""

    def __init__(
        self,
        dark_mode: bool,
        expand_advanced: bool,
        parent=None,
        loc: Optional[dict[str, str]] = None,
    ) -> None:
        super().__init__(parent)
        L = loc or {}
        self.setWindowTitle(L.get("dlg_settings_title", "Settings"))
        self.setMinimumWidth(360)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.theme_combo = QComboBox()
        self.theme_combo.addItem("SmartBoot Classic (Light)", False)
        self.theme_combo.addItem("Dark Mode", True)
        self.theme_combo.setCurrentIndex(1 if dark_mode else 0)
        form.addRow(L.get("dlg_settings_theme", "Appearance:"), self.theme_combo)

        self.expand_chk = QCheckBox(L.get("dlg_settings_expand", "Expand advanced panels by default"))
        self.expand_chk.setChecked(expand_advanced)
        layout.addLayout(form)
        layout.addWidget(self.expand_chk)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)


class AboutDialog(QDialog):
    """About SmartBoot dialog."""

    def __init__(self, parent=None, loc: Optional[dict[str, str]] = None) -> None:
        super().__init__(parent)
        L = loc or {}
        self.setWindowTitle(L.get("dlg_about_title", "About SmartBoot"))
        self.setFixedWidth(400)

        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        icon_lbl = QLabel()
        icon_lbl.setPixmap(get_icon("app_logo", 48).pixmap(48, 48))
        desc = L.get("dlg_about_desc", "Cross-Platform Bootable USB Creator")
        info_lbl = QLabel(
            f"<b>SmartBoot</b><br>"
            f"{desc}<br><br>"
            f"<small>Platform: {platform.system()} ({platform.machine()})<br>"
            f"Python {sys.version.split()[0]} · PyQt6</small>"
        )
        info_lbl.setWordWrap(True)
        top.addWidget(icon_lbl)
        top.addWidget(info_lbl, 1)
        layout.addLayout(top)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        btns.accepted.connect(self.accept)
        layout.addWidget(btns)
