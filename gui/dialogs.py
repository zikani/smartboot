"""
Rufus-inspired modal and utility dialogs for SmartBoot (PyQt6):
  - ChecksumDialog (MD5, SHA1, SHA256, SHA512 + expected hash verification)
  - WriteModeDialog (ISOHybrid ISO Image mode vs DD Image mode prompt)
  - WindowsExperienceDialog (Windows 11/10 setup customizations)
  - LogDialog (Live application log viewer with copy/save/clear)
  - AboutDialog
"""

from __future__ import annotations

import os
from typing import Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QTextEdit,
    QVBoxLayout,
)

from core.iso_manager import ISOManager
from core.models import ChecksumResult, WindowsCustomizeOptions, WriteMode
from core.version import __version__
from gui.worker import ChecksumWorker
from resources.icons import get_icon
from utils.logger import add_log_listener, remove_log_listener


class ChecksumDialog(QDialog):
    """Rufus-style Checksums dialog computing MD5, SHA1, SHA256, and SHA512."""

    def __init__(self, iso_manager: ISOManager, file_path: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Checksums")
        self.setMinimumWidth(560)
        self._iso_manager = iso_manager
        self._file_path = file_path
        self._worker: Optional[ChecksumWorker] = None

        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        file_lbl = QLabel(f"<b>File:</b> {os.path.basename(file_path)}")
        file_lbl.setWordWrap(True)
        layout.addWidget(file_lbl)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        layout.addWidget(self._progress)

        self._status_lbl = QLabel("Computing MD5, SHA1, SHA256, SHA512…")
        layout.addWidget(self._status_lbl)

        form = QFormLayout()
        form.setSpacing(6)
        self._fields = {}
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
        self._expected_edit = QLineEdit()
        self._expected_edit.setFont(mono)
        self._expected_edit.setPlaceholderText("Paste expected MD5, SHA1, SHA256, or SHA512…")
        self._expected_edit.textChanged.connect(self._check_match)
        self._match_lbl = QLabel("")
        v_layout.addWidget(self._expected_edit)
        v_layout.addWidget(self._match_lbl)
        layout.addWidget(verify_box)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

        self._start_hashing()

    def _start_hashing(self) -> None:
        self._worker = ChecksumWorker(self._iso_manager, self._file_path, self)
        self._worker.progress.connect(self._on_progress)
        self._worker.completed.connect(self._on_completed)
        self._worker.error.connect(self._on_error)
        self._worker.start()

    def _on_progress(self, pct: int, msg: str) -> None:
        self._progress.setValue(pct)
        self._status_lbl.setText(msg)

    def _on_completed(self, res: ChecksumResult) -> None:
        self._progress.setValue(100)
        self._status_lbl.setText(f"Done in {res.elapsed_seconds:.2f} s")
        self._fields["MD5"].setText(res.md5)
        self._fields["SHA1"].setText(res.sha1)
        self._fields["SHA256"].setText(res.sha256)
        self._fields["SHA512"].setText(res.sha512)
        self._check_match()

    def _on_error(self, msg: str) -> None:
        self._status_lbl.setText(f"Error: {msg}")

    def _check_match(self) -> None:
        expected = self._expected_edit.text().strip().lower()
        if not expected:
            self._match_lbl.setText("")
            return
        computed = {
            algo: edit.text().strip().lower()
            for algo, edit in self._fields.items()
            if edit.text().strip()
        }
        if not computed:
            self._match_lbl.setText("Waiting for checksum calculation…")
            return
        for algo, digest in computed.items():
            if digest == expected:
                self._match_lbl.setText(
                    f"<span style='color:#2e7d32;font-weight:bold;'>✓ Matches {algo}</span>"
                )
                return
        self._match_lbl.setText(
            "<span style='color:#c62828;font-weight:bold;'>✗ Does not match any computed hash</span>"
        )

    @staticmethod
    def _copy(text: str) -> None:
        if text:
            QApplication.clipboard().setText(text)

    def closeEvent(self, event) -> None:
        if self._worker and self._worker.isRunning():
            self._worker.cancel()
            self._worker.wait(2000)
        super().closeEvent(event)


class WriteModeDialog(QDialog):
    """Rufus ISOHybrid prompt: ISO Image mode vs DD Image mode."""

    def __init__(self, iso_name: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("ISOHybrid image detected")
        self.setMinimumWidth(430)

        layout = QVBoxLayout(self)
        intro = QLabel(
            f"<b>{iso_name}</b> is an ISOHybrid image.<br><br>"
            "This means it can be written either in ISO Image (file copy) mode "
            "or in DD Image (raw block copy) mode.<br>"
            "Please select the mode you want to use:"
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self._iso_rb = QRadioButton("Write in ISO Image mode (Recommended)")
        self._dd_rb = QRadioButton("Write in DD Image mode")
        self._iso_rb.setChecked(True)
        layout.addWidget(self._iso_rb)
        layout.addWidget(self._dd_rb)

        hint = QLabel(
            "Note: If you have trouble booting from ISO Image mode, retry using DD Image mode."
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray; font-size: 9pt;")
        layout.addWidget(hint)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def selected_mode(self) -> WriteMode:
        return WriteMode.DD if self._dd_rb.isChecked() else WriteMode.ISO


class WindowsExperienceDialog(QDialog):
    """Rufus Windows User Experience (WUE) customization dialog."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Windows User Experience")
        self.setMinimumWidth(450)

        layout = QVBoxLayout(self)
        info = QLabel(
            "Customize your Windows installation by generating an <b>autounattend.xml</b> "
            "configuration on the target drive:"
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        self._bypass_tpm = QCheckBox(
            "Remove requirement for 4GB+ RAM, Secure Boot and TPM 2.0"
        )
        self._bypass_msa = QCheckBox("Remove requirement for an online Microsoft account")
        self._create_local = QCheckBox("Create a local account with username:")
        self._user_edit = QLineEdit()
        self._user_edit.setPlaceholderText("e.g. Admin")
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
        any_selected = any(
            [
                self._bypass_tpm.isChecked(),
                self._bypass_msa.isChecked(),
                self._create_local.isChecked(),
                self._disable_telemetry.isChecked(),
                self._disable_bitlocker.isChecked(),
            ]
        )
        return WindowsCustomizeOptions(
            enabled=any_selected,
            bypass_tpm_ram_secureboot=self._bypass_tpm.isChecked(),
            bypass_online_account=self._bypass_msa.isChecked(),
            disable_data_collection=self._disable_telemetry.isChecked(),
            disable_bitlocker=self._disable_bitlocker.isChecked(),
            create_local_account=self._create_local.isChecked(),
            local_username=self._user_edit.text().strip(),
        )


class LogDialog(QDialog):
    """Live application log window connected to the SmartBoot logger."""

    _append_signal = pyqtSignal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("SmartBoot Log")
        self.resize(640, 400)

        layout = QVBoxLayout(self)
        self._edit = QTextEdit()
        self._edit.setReadOnly(True)
        mono = QFont("Monospace", 9)
        mono.setStyleHint(QFont.StyleHint.TypeWriter)
        self._edit.setFont(mono)
        layout.addWidget(self._edit)

        btn_row = QHBoxLayout()
        save_btn = QPushButton("Save…")
        save_btn.clicked.connect(self._save_log)
        copy_btn = QPushButton("Copy")
        copy_btn.clicked.connect(lambda: QApplication.clipboard().setText(self._edit.toPlainText()))
        clear_btn = QPushButton("Clear")
        clear_btn.clicked.connect(self._edit.clear)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.hide)

        btn_row.addWidget(save_btn)
        btn_row.addWidget(copy_btn)
        btn_row.addWidget(clear_btn)
        btn_row.addStretch()
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

        self._append_signal.connect(self._on_append)
        add_log_listener(self._emit_line)

    def _emit_line(self, line: str) -> None:
        self._append_signal.emit(line)

    def _on_append(self, line: str) -> None:
        self._edit.append(line)
        sb = self._edit.verticalScrollBar()
        sb.setValue(sb.maximum())

    def append_line(self, line: str) -> None:
        self._on_append(line)

    def _save_log(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Log", "smartboot.log", "Log Files (*.log *.txt);;All Files (*)"
        )
        if path:
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(self._edit.toPlainText())
            except OSError as exc:
                QMessageBox.warning(self, "Save Error", f"Could not save log: {exc}")

    def closeEvent(self, event) -> None:
        event.ignore()
        self.hide()

    def cleanup(self) -> None:
        remove_log_listener(self._emit_line)


class AboutDialog(QDialog):
    """About SmartBoot dialog."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("About SmartBoot")
        self.setFixedSize(410, 290)
        layout = QVBoxLayout(self)

        icon_lbl = QLabel()
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_lbl.setPixmap(get_icon("app_logo", 48).pixmap(48, 48))

        title = QLabel(f"SmartBoot {__version__}")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setFont(QFont("Sans", 15, QFont.Weight.Bold))

        desc = QLabel(
            "Cross-platform bootable USB media creator inspired by Rufus (PyQt6).\n\n"
            "• Real ISO9660 / Joliet / El Torito / Hybrid / UDF inspection\n"
            "• BIOS, UEFI, Dual, FreeDOS, Syslinux & GRUB2 boot modes\n"
            "• ISO Image, DD Image & Windows To Go deployment\n"
            "• Windows User Experience & Linux persistence support\n"
            "• Multi-hash checksum verification & bad-block scanning\n\n"
            "MIT License"
        )
        desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        desc.setWordWrap(True)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        btns.accepted.connect(self.accept)

        layout.addWidget(icon_lbl)
        layout.addWidget(title)
        layout.addWidget(desc)
        layout.addStretch()
        layout.addWidget(btns)
