"""Supporting dialogs for SmartBoot:
- ChecksumDialog (MD5, SHA1, SHA256, SHA512 + expected hash verification)
- WriteModeDialog (ISOHybrid prompt: ISO Image mode vs DD Image mode)
- WindowsExperienceDialog (Windows 11/10 autounattend customizations)
- DownloadIsoDialog (Hardened HTTPS-by-default OS image downloader with SHA-256 verification)
- LogDialog (Separate live log window with timestamps, rotating persistence, and JSON export)
- BootloaderStatusDialog (In-app bootloader and UEFI:NTFS provenance/status viewer)
- SettingsDialog (Theme and advanced panels behavior)
- AboutDialog
"""

from __future__ import annotations

import json
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from bootloader.installer import BootloaderInstaller
from gui.icons import get_icon
from gui.worker import ChecksumThread, DownloadThread
from imaging.downloader import OFFICIAL_ISO_CATALOG, normalize_sha256
from imaging.iso import ChecksumResult
from imaging.windows_iso import (
    WINDOWS_RELEASE_CATALOG,
    WindowsIsoError,
    fetch_windows_skus,
    resolve_windows_download_link,
)
from imaging.writer import WindowsCustomizeOptions
from usb.devices import format_size


class ChecksumDialog(QDialog):
    """SmartBoot Checksums window computing MD5, SHA1, SHA256, and SHA512."""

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
            copy_btn.setFixedWidth(72)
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
    """SmartBoot Windows User Experience (WUE) customization dialog."""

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
        self._same_region = QCheckBox("Set a regional option to the same values as this user's")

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
    """Hardened streaming HTTPS-by-default official OS/utility image downloader dialog."""

    def __init__(self, download_dir: Optional[Path] = None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Download ISO Image")
        self.setMinimumWidth(560)
        self._dir = download_dir or (Path.home() / "Downloads")
        self._thread: Optional[DownloadThread] = None
        self.downloaded_path: Optional[Path] = None
        self.downloaded_sha256: str = ""
        self.downloaded_verified: bool = False

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self._catalog_combo = QComboBox()
        for item in OFFICIAL_ISO_CATALOG:
            self._catalog_combo.addItem(item.display_label(), item)
        self._catalog_combo.addItem("Custom HTTPS URL…", None)
        self._catalog_combo.currentIndexChanged.connect(self._on_catalog_changed)
        form.addRow("Image:", self._catalog_combo)

        self._url_edit = QLineEdit()
        self._url_edit.setPlaceholderText("https://...")
        form.addRow("URL:", self._url_edit)

        self._sha256_edit = QLineEdit()
        mono = QFont("Monospace", 9)
        mono.setStyleHint(QFont.StyleHint.TypeWriter)
        self._sha256_edit.setFont(mono)
        self._sha256_edit.setPlaceholderText("Optional 64-hex SHA-256 digest to verify on completion")
        form.addRow("Expected SHA-256:", self._sha256_edit)

        dest_row = QHBoxLayout()
        self._dest_edit = QLineEdit()
        browse_btn = QPushButton("Browse…")
        browse_btn.clicked.connect(self._browse_dest)
        dest_row.addWidget(self._dest_edit, 1)
        dest_row.addWidget(browse_btn)
        form.addRow("Save to:", dest_row)
        layout.addLayout(form)

        self._allow_http_chk = QCheckBox("Allow insecure HTTP (not recommended)")
        self._allow_http_chk.setChecked(False)
        self._allow_http_chk.setToolTip(
            "SmartBoot enforces HTTPS-only downloads and blocks HTTPS→HTTP downgrade redirects unless explicitly opted in."
        )
        layout.addWidget(self._allow_http_chk)

        fido_box = QGroupBox("Windows Retail ISO Lookup (Fido)")
        fido_lay = QVBoxLayout(fido_box)
        fido_row1 = QHBoxLayout()
        self._win_release_combo = QComboBox()
        for rel in WINDOWS_RELEASE_CATALOG:
            self._win_release_combo.addItem(rel.label(), rel)
        self._win_fetch_skus_btn = QPushButton("Fetch Languages…")
        self._win_fetch_skus_btn.clicked.connect(self._fetch_windows_languages)
        fido_row1.addWidget(self._win_release_combo, 1)
        fido_row1.addWidget(self._win_fetch_skus_btn)
        fido_lay.addLayout(fido_row1)

        fido_row2 = QHBoxLayout()
        self._win_lang_combo = QComboBox()
        self._win_lang_combo.setEnabled(False)
        self._win_resolve_btn = QPushButton("Resolve Official Link")
        self._win_resolve_btn.setEnabled(False)
        self._win_resolve_btn.clicked.connect(self._resolve_windows_link)
        fido_row2.addWidget(self._win_lang_combo, 1)
        fido_row2.addWidget(self._win_resolve_btn)
        fido_lay.addLayout(fido_row2)
        self._fido_session_id = ""
        layout.addWidget(fido_box)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        layout.addWidget(self._progress)

        self._status = QLabel("Ready to download (HTTPS-only by default).")
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self._start_btn = QPushButton("Download")
        self._start_btn.clicked.connect(self._start_download)
        self._close_btn = QPushButton("Close")
        self._close_btn.clicked.connect(self._on_cancel_or_close)
        btn_row.addWidget(self._start_btn)
        btn_row.addWidget(self._close_btn)
        layout.addLayout(btn_row)

        self._on_catalog_changed()

    def _fetch_windows_languages(self) -> None:
        release = self._win_release_combo.currentData()
        if release is None:
            return
        self._status.setText("Contacting Microsoft for available languages…")
        QApplication.processEvents()
        try:
            sid, skus = fetch_windows_skus(release)
        except (WindowsIsoError, ValueError) as exc:
            self._status.setText(f"Fido lookup failed: {exc}")
            return
        self._fido_session_id = sid
        self._win_lang_combo.clear()
        for sku in skus:
            self._win_lang_combo.addItem(sku.localized_language or sku.language, sku)
        self._win_lang_combo.setEnabled(bool(skus))
        self._win_resolve_btn.setEnabled(bool(skus))
        self._status.setText(f"Loaded {len(skus)} official Windows languages.")

    def _resolve_windows_link(self) -> None:
        release = self._win_release_combo.currentData()
        sku = self._win_lang_combo.currentData()
        if release is None or sku is None or not self._fido_session_id:
            return
        self._status.setText("Resolving signed Microsoft ISO link…")
        QApplication.processEvents()
        try:
            link = resolve_windows_download_link(release, sku, self._fido_session_id)
        except (WindowsIsoError, ValueError) as exc:
            self._status.setText(f"Fido link failed: {exc}")
            return
        self._catalog_combo.setCurrentIndex(self._catalog_combo.count() - 1)
        self._url_edit.setText(link.url)
        slug = f"{release.os_name.lower().replace(' ', '_')}_{release.arch}.iso"
        self._dest_edit.setText(str(self._dir / slug))
        self._status.setText(f"Resolved {release.os_name} ({link.language}). {link.expires_note}")

    def _on_catalog_changed(self) -> None:
        item = self._catalog_combo.currentData()
        if item is not None:
            self._url_edit.setText(item.url)
            self._url_edit.setReadOnly(True)
            self._dest_edit.setText(str(self._dir / item.filename))
            pinned = getattr(item, "expected_sha256", "") or ""
            self._sha256_edit.setText(pinned)
            self._sha256_edit.setReadOnly(bool(pinned))
        else:
            self._url_edit.setReadOnly(False)
            self._url_edit.clear()
            self._sha256_edit.setReadOnly(False)
            self._sha256_edit.clear()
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
        dest_text = self._dest_edit.text().strip()
        allow_http = self._allow_http_chk.isChecked()
        lower_url = url.lower()
        if not lower_url.startswith(("http://", "https://")):
            QMessageBox.warning(self, "Download ISO", "Please enter a valid HTTPS URL.")
            return
        if lower_url.startswith("http://") and not allow_http:
            QMessageBox.warning(
                self,
                "Download ISO",
                "Plain HTTP is blocked by default for security.\n\n"
                "Use an HTTPS URL or check 'Allow insecure HTTP (not recommended)' to opt in.",
            )
            return
        try:
            expected_sha = normalize_sha256(self._sha256_edit.text())
        except ValueError as exc:
            QMessageBox.warning(self, "Download ISO", str(exc))
            return
        if not dest_text:
            QMessageBox.warning(self, "Download ISO", "Please specify a destination file path.")
            return
        dest = Path(dest_text)
        self._start_btn.setEnabled(False)
        self._close_btn.setText("Cancel")
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._status.setText("Connecting…")
        self._thread = DownloadThread(
            url,
            dest,
            self,
            allow_http=allow_http,
            expected_sha256=expected_sha,
        )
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
        self.downloaded_sha256 = self._thread.sha256 if self._thread else ""
        self.downloaded_verified = self._thread.verified if self._thread else False
        self._progress.setRange(0, 100)
        self._progress.setValue(100)
        if self.downloaded_verified:
            self._status.setText(f"Verified SHA-256 ({self.downloaded_sha256[:12]}…): {saved_path.name}")
        elif self.downloaded_sha256:
            self._status.setText(f"Downloaded (SHA-256 {self.downloaded_sha256[:12]}…): {saved_path.name}")
        else:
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
    """Dedicated SmartBoot Live Log window with timestamps, rotating session file, and JSON export."""

    MAX_LOG_BYTES = 2 * 1024 * 1024

    def __init__(
        self,
        parent=None,
        *,
        log_path: Optional[Path] = None,
        diagnostics_provider: Optional[Callable[[], dict]] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Log")
        self.resize(680, 400)
        self._log_path = log_path or (Path.home() / ".config" / "smartboot" / "smartboot-session.log")
        self._diagnostics_provider = diagnostics_provider
        self._entries: list[dict[str, str]] = []

        layout = QVBoxLayout(self)
        self._edit = QPlainTextEdit()
        self._edit.setReadOnly(True)
        mono = QFont("Monospace", 9)
        mono.setStyleHint(QFont.StyleHint.TypeWriter)
        self._edit.setFont(mono)
        layout.addWidget(self._edit)

        self._path_label = QLabel(f"Session log: {self._log_path}")
        self._path_label.setWordWrap(True)
        layout.addWidget(self._path_label)

        row = QHBoxLayout()
        self._save_btn = QPushButton("Save")
        self._save_btn.clicked.connect(self._save)
        self._export_json_btn = QPushButton("Export JSON…")
        self._export_json_btn.clicked.connect(self._export_json)
        self._copy_btn = QPushButton("Copy")
        self._copy_btn.clicked.connect(lambda: QApplication.clipboard().setText(self._edit.toPlainText()))
        self._clear_btn = QPushButton("Clear")
        self._clear_btn.clicked.connect(self._clear)
        self._close_btn = QPushButton("Close")
        self._close_btn.clicked.connect(self.hide)

        row.addWidget(self._save_btn)
        row.addWidget(self._export_json_btn)
        row.addWidget(self._copy_btn)
        row.addWidget(self._clear_btn)
        row.addStretch()
        row.addWidget(self._close_btn)
        layout.addLayout(row)

    @property
    def log_path(self) -> Path:
        return self._log_path

    def set_diagnostics_provider(self, provider: Callable[[], dict]) -> None:
        self._diagnostics_provider = provider

    def entries(self) -> list[dict[str, str]]:
        return list(self._entries)

    def append_line(self, text: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {text}"
        self._entries.append({"timestamp": ts, "message": text})
        self._edit.appendPlainText(line)
        self._persist_line(line)

    def _persist_line(self, line: str) -> None:
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            if self._log_path.exists() and self._log_path.stat().st_size >= self.MAX_LOG_BYTES:
                backup = self._log_path.with_name(f"{self._log_path.name}.1")
                try:
                    backup.unlink(missing_ok=True)
                except OSError:
                    pass
                self._log_path.replace(backup)
            with self._log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    def build_diagnostics_payload(self) -> dict:
        extra = {}
        if self._diagnostics_provider is not None:
            try:
                extra = self._diagnostics_provider() or {}
            except Exception as exc:
                extra = {"diagnostics_error": str(exc)}
        return {
            "app": "SmartBoot 2.0",
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "platform": {
                "system": platform.system(),
                "release": platform.release(),
                "machine": platform.machine(),
                "python": sys.version.split()[0],
            },
            "session_log_path": str(self._log_path),
            "diagnostics": extra,
            "entries": list(self._entries),
        }

    def export_json_to(self, path: Path) -> Path:
        payload = self.build_diagnostics_payload()
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return path

    def _clear(self) -> None:
        self._entries.clear()
        self._edit.clear()

    def _save(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Log", "smartboot.log", "Log files (*.log *.txt)"
        )
        if path:
            try:
                Path(path).write_text(self._edit.toPlainText(), encoding="utf-8")
            except OSError as exc:
                QMessageBox.warning(self, "Save Error", str(exc))

    def _export_json(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Diagnostic Report (JSON)", "smartboot-diagnostics.json", "JSON files (*.json)"
        )
        if path:
            try:
                self.export_json_to(Path(path))
            except OSError as exc:
                QMessageBox.warning(self, "Export Error", str(exc))


class BootloaderStatusDialog(QDialog):
    """In-app viewer for bootloader host support and verified UEFI:NTFS provenance."""

    _LABELS = {
        "freedos": "FreeDOS",
        "msdos": "MS-DOS",
        "syslinux": "Syslinux 6.x",
        "syslinux4": "Syslinux 4.x",
        "grub2": "GRUB 2",
        "grub4dos": "GRUB4DOS",
        "reactos": "ReactOS",
        "uefi_shell": "UEFI Shell",
        "uefi_ntfs": "UEFI:NTFS",
    }

    def __init__(self, installer: BootloaderInstaller, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Bootloader & UEFI:NTFS Status")
        self.resize(700, 380)
        self._installer = installer
        self._report: dict[str, dict[str, object]] = {}

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Host availability and provenance verification for built-in bootloader modes and UEFI:NTFS. "
            "Use <code>scripts/fetch_upstream_bootloaders.py</code> to fetch pinned upstream UEFI:NTFS binaries."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["Component", "Status", "Details / Provenance"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)

        btn_row = QHBoxLayout()
        self._refresh_btn = QPushButton("Refresh")
        self._refresh_btn.clicked.connect(self.refresh)
        self._import_btn = QPushButton("Import Offline Bundle…")
        self._import_btn.clicked.connect(self._import_bundle)
        self._audit_btn = QPushButton("Audit EFI Security…")
        self._audit_btn.clicked.connect(lambda: SecureBootAuditDialog(self).exec())
        self._copy_json_btn = QPushButton("Copy JSON")
        self._copy_json_btn.clicked.connect(self._copy_json)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(self._refresh_btn)
        btn_row.addWidget(self._import_btn)
        btn_row.addWidget(self._audit_btn)
        btn_row.addWidget(self._copy_json_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

        self.refresh()

    def _import_bundle(self) -> None:
        from bootloader.offline_bundle import import_offline_bundle, offline_bundle_dir

        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Import Verified Offline Bootloader Bundle",
            "",
            "Bundle archives (*.tar.gz *.tgz);;All files (*.*)",
        )
        if not chosen:
            return
        try:
            res = import_offline_bundle(Path(chosen), offline_bundle_dir(self._installer.app_root))
        except Exception as exc:
            QMessageBox.warning(self, "Import Failed", str(exc))
            return
        QMessageBox.information(
            self,
            "Offline Bundle Imported",
            f"Verified and imported {len(res.verified_files)} file(s).",
        )
        self.refresh()

    def refresh(self) -> None:
        self._report = self._installer.verify_provenance_report()
        keys = list(self._report.keys())
        self.table.setRowCount(len(keys))
        for row_idx, key in enumerate(keys):
            entry = self._report[key]
            ok = bool(entry.get("supported"))
            name_item = QTableWidgetItem(self._LABELS.get(key, key))
            status_item = QTableWidgetItem("Verified / Ready" if ok else "Unavailable")
            status_item.setForeground(QColor("#15803d" if ok else "#b45309"))

            details = str(entry.get("reason") or "")
            sha = str(entry.get("sha256") or "")
            if ok and sha:
                details = f"SHA-256: {sha}"
            elif ok and not details:
                details = "Ready on this host"
            detail_item = QTableWidgetItem(details)
            detail_item.setToolTip(details)

            self.table.setItem(row_idx, 0, name_item)
            self.table.setItem(row_idx, 1, status_item)
            self.table.setItem(row_idx, 2, detail_item)

    def _copy_json(self) -> None:
        QApplication.clipboard().setText(json.dumps(self._report, indent=2))


class SecureBootAuditDialog(QDialog):
    """In-app viewer for PE Authenticode digest, UEFI DBX revocation, and SBAT auditing."""

    def __init__(self, parent=None, *, initial_target: Optional[Path] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Secure Boot / DBX / SBAT Audit")
        self.resize(780, 420)
        self._reports: list = []

        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self._target_edit = QLineEdit()
        self._target_edit.setPlaceholderText("Select an .efi binary, ISO image, or mounted folder…")
        browse_btn = QPushButton("Browse File…")
        browse_btn.clicked.connect(self._browse_file)
        scan_btn = QPushButton("Audit")
        scan_btn.clicked.connect(self.run_audit)
        top.addWidget(self._target_edit, 1)
        top.addWidget(browse_btn)
        top.addWidget(scan_btn)
        layout.addLayout(top)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["File", "Arch", "Signed", "Authenticode SHA-256", "DBX / SBAT", "Notes"]
        )
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)

        btns = QHBoxLayout()
        copy_btn = QPushButton("Copy JSON")
        copy_btn.clicked.connect(self._copy_json)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        btns.addWidget(copy_btn)
        btns.addStretch(1)
        btns.addWidget(close_btn)
        layout.addLayout(btns)

        if initial_target is not None:
            self._target_edit.setText(str(initial_target))
            self.run_audit()

    def _browse_file(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Select EFI binary or ISO image to audit",
            self._target_edit.text(),
            "EFI / ISO (*.efi *.iso);;All files (*.*)",
        )
        if chosen:
            self._target_edit.setText(chosen)
            self.run_audit()

    def run_audit(self) -> None:
        from security.pki import audit_image_or_directory

        text = self._target_edit.text().strip()
        if not text:
            return
        target = Path(text)
        if not target.exists():
            QMessageBox.warning(self, "Audit Error", f"Target not found:\n{target}")
            return
        self._reports = audit_image_or_directory(target)
        self.table.setRowCount(len(self._reports))
        for i, rep in enumerate(self._reports):
            revoked = rep.dbx_revoked or rep.sbat_status == "revoked"
            dbx_sbat = "REVOKED" if revoked else f"DBX OK / SBAT {rep.sbat_status}"
            notes = "; ".join(rep.warnings) if rep.warnings else "No issues detected"
            self.table.setItem(i, 0, QTableWidgetItem(Path(rep.path).name))
            self.table.setItem(i, 1, QTableWidgetItem(rep.architecture))
            self.table.setItem(i, 2, QTableWidgetItem("Yes" if rep.has_security_directory else "No"))
            self.table.setItem(i, 3, QTableWidgetItem(rep.authenticode_sha256[:16] + ("…" if rep.authenticode_sha256 else "")))
            status_item = QTableWidgetItem(dbx_sbat)
            status_item.setForeground(QColor("#b91c1c" if revoked else "#15803d"))
            self.table.setItem(i, 4, status_item)
            note_item = QTableWidgetItem(notes)
            note_item.setToolTip(notes)
            self.table.setItem(i, 5, note_item)

    def _copy_json(self) -> None:
        QApplication.clipboard().setText(json.dumps([r.to_dict() for r in self._reports], indent=2))


class SettingsDialog(QDialog):
    """SmartBoot Application Settings dialog."""

    def __init__(
        self,
        dark_mode: bool,
        expand_advanced: bool,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(360)

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.theme_combo = QComboBox()
        self.theme_combo.addItem("SmartBoot Classic (Light)", False)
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
    """About SmartBoot dialog."""

    def __init__(
        self,
        parent=None,
        *,
        on_open_bootloader_status: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("About SmartBoot")
        self.setFixedWidth(420)

        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        icon_lbl = QLabel()
        icon_lbl.setPixmap(get_icon("app_logo", 48).pixmap(48, 48))
        info_lbl = QLabel(
            f"<b>SmartBoot</b><br>"
            f"Cross-Platform Bootable USB Creator<br><br>"
            f"<small>Platform: {platform.system()} ({platform.machine()})<br>"
            f"Python {sys.version.split()[0]} · PyQt6</small>"
        )
        info_lbl.setWordWrap(True)
        top.addWidget(icon_lbl)
        top.addWidget(info_lbl, 1)
        layout.addLayout(top)

        btn_row = QHBoxLayout()
        if on_open_bootloader_status is not None:
            status_btn = QPushButton("Bootloader Status…")
            status_btn.clicked.connect(on_open_bootloader_status)
            btn_row.addWidget(status_btn)
        btn_row.addStretch(1)
        ok_btn = QPushButton("OK")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self.accept)
        btn_row.addWidget(ok_btn)
        layout.addLayout(btn_row)


class DestructiveWriteConfirmDialog(QDialog):
    """High-safety confirmation dialog displaying full target drive metadata and typed confirmation."""

    def __init__(
        self,
        device,
        *,
        source_summary: str,
        scheme: str,
        target_system: str,
        filesystem: str,
        volume_label: str,
        write_mode: str,
        verify_after_write: bool,
        bad_block_desc: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Confirm Destructive Write")
        self.setMinimumWidth(460)
        self.expected_token = device.confirmation_token()

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        warn_lbl = QLabel(
            "<b>WARNING:</b> All existing data and partitions on the selected drive "
            "will be <b>permanently destroyed</b>."
        )
        warn_lbl.setWordWrap(True)
        layout.addWidget(warn_lbl)

        card = QPlainTextEdit()
        card.setReadOnly(True)
        card.setMaximumHeight(168)
        card_lines = [
            device.detail_summary(),
            "-" * 42,
            f"Source: {source_summary}",
            f"Layout: {scheme.upper()} / {target_system} | FS: {filesystem} | Label: {volume_label}",
            f"Write mode: {write_mode.upper()} | Post-write verify: {'Yes' if verify_after_write else 'No'}",
        ]
        if bad_block_desc:
            card_lines.append(f"Bad-block check: {bad_block_desc}")
        card.setPlainText("\n".join(card_lines))
        layout.addWidget(card)

        if not getattr(device, "removable", True):
            fixed_note = QLabel(
                "<b>Notice:</b> This device is reported as a fixed / non-removable USB hard drive. "
                "Double-check the serial number and size before confirming."
            )
            fixed_note.setWordWrap(True)
            layout.addWidget(fixed_note)

        prompt_lbl = QLabel(f"Type <b>{self.expected_token}</b> to enable erasing this drive:")
        layout.addWidget(prompt_lbl)

        self.confirm_edit = QLineEdit()
        self.confirm_edit.setPlaceholderText(self.expected_token)
        layout.addWidget(self.confirm_edit)

        self._match_hint = QLabel("")
        self._match_hint.setWordWrap(True)
        layout.addWidget(self._match_hint)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.ok_button = btns.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_button.setText("ERASE && START")
        self.ok_button.setEnabled(False)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

        self.confirm_edit.textChanged.connect(self._on_text_changed)

    def _on_text_changed(self, text: str) -> None:
        matched = text.strip() == self.expected_token
        self.ok_button.setEnabled(matched)
        if not text.strip():
            self._match_hint.setText("")
        elif matched:
            self._match_hint.setText("Device identifier matched.")
        else:
            self._match_hint.setText(f"Waiting for exact match: {self.expected_token}")

