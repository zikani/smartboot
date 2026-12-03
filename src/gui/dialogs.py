"""Rufus-matched supporting dialogs for SmartBoot:
- ChecksumDialog (MD5, SHA1, SHA256, SHA512 + expected hash verification)
- WriteModeDialog (ISOHybrid prompt: ISO Image mode vs DD Image mode)
- WindowsExperienceDialog (Windows 11/10 autounattend customizations)
- LogDialog (Separate live log window with Save, Copy, Clear)
- SettingsDialog (Theme, update policy, advanced panels behavior)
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
from gui.worker import ChecksumThread
from imaging.iso import ChecksumResult
from imaging.writer import WindowsCustomizeOptions


class ChecksumDialog(QDialog):
    """Rufus-style Checksums window computing MD5, SHA1, SHA256, and SHA512."""

    def __init__(self, image_path: Path, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Checksums")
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
            copy_btn = QPushButton("Copy")
            copy_btn.setFixedWidth(56)
            copy_btn.clicked.connect(lambda _, e=edit: self._copy(e.text()))
            row.addWidget(edit)
            row.addWidget(copy_btn)
            form.addRow(f"{algo}:", row)
            self._fields[algo] = edit

        layout.addLayout(form)

        verify_box = QGroupBox("Verify against expected checksum")
        v_layout = QVBoxLayout(verify_box)
        self._expected = QLineEdit()
        self._expected.setFont(mono)
        self._expected.setPlaceholderText("Paste expected MD5, SHA1, SHA256, or SHA512…")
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
    """Rufus ISOHybrid prompt: ISO Image mode vs DD Image mode."""

    def __init__(self, iso_name: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("ISOHybrid image detected")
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
    """Rufus Windows User Experience (WUE) customization dialog."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Windows User Experience")
        self.setMinimumWidth(440)

        layout = QVBoxLayout(self)
        intro = QLabel("Customize your Windows installation:")
        layout.addWidget(intro)

        self._bypass_tpm = QCheckBox("Remove requirement for 4GB+ RAM, Secure Boot and TPM 2.0")
        self._bypass_msa = QCheckBox("Remove requirement for an online Microsoft account")
        self._create_local = QCheckBox("Create a local account with username:")
        self._user_edit = QLineEdit()
        self._user_edit.setPlaceholderText("Admin")
        self._user_edit.setEnabled(False)
        self._create_local.toggled.connect(self._user_edit.setEnabled)

        self._disable_telemetry = QCheckBox("Disable data collection (Skip privacy questions)")
        self._disable_bitlocker = QCheckBox("Disable BitLocker automatic device encryption")

        layout.addWidget(self._bypass_tpm)
        layout.addWidget(self._bypass_msa)

        user_row = QHBoxLayout()
        user_row.addWidget(self._create_local)
        user_row.addWidget(self._user_edit)
        layout.addLayout(user_row)

        layout.addWidget(self._disable_telemetry)
        layout.addWidget(self._disable_bitlocker)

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
        )


class LogDialog(QDialog):
    """Dedicated Rufus-style Live Log window (Save, Copy, Clear, Close)."""

    def __init__(self, parent=None) -> None:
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
        save_btn = QPushButton("Save")
        save_btn.clicked.connect(self._save)
        copy_btn = QPushButton("Copy")
        copy_btn.clicked.connect(lambda: QApplication.clipboard().setText(self._edit.toPlainText()))
        clear_btn = QPushButton("Clear")
        clear_btn.clicked.connect(self._edit.clear)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.hide)

        row.addWidget(save_btn)
        row.addWidget(copy_btn)
        row.addWidget(clear_btn)
        row.addStretch()
        row.addWidget(close_btn)
        layout.addLayout(row)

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
    """Rufus-style Application Settings dialog."""

    def __init__(self, dark_mode: bool, expand_advanced: bool, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(360)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.theme_combo = QComboBox()
        self.theme_combo.addItem("Rufus Classic (Light)", False)
        self.theme_combo.addItem("Dark Mode", True)
        self.theme_combo.setCurrentIndex(1 if dark_mode else 0)
        form.addRow("Appearance:", self.theme_combo)

        self.expand_chk = QCheckBox("Expand advanced panels by default")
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
    """Rufus-style About SmartBoot dialog."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("About SmartBoot")
        self.setFixedWidth(400)

        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        icon_lbl = QLabel()
        icon_lbl.setPixmap(get_icon("app_logo", 48).pixmap(48, 48))
        info_lbl = QLabel(
            "<b>SmartBoot</b><br>"
            "Rufus-inspired Bootable USB Creator<br><br>"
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
