"""MainWindow for SmartBoot (PyQt6)."""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from pathlib import Path

from PyQt6.QtCore import QSize, Qt, QTimer
from PyQt6.QtGui import QAction, QDragEnterEvent, QDropEvent, QFont, QKeySequence, QShortcut, QStandardItemModel
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from bootloader.installer import BootloaderInstaller
from gui.dialogs import (
    AboutDialog,
    BootloaderStatusDialog,
    ChecksumDialog,
    DestructiveWriteConfirmDialog,
    DownloadIsoDialog,
    LogDialog,
    SecureBootAuditDialog,
    SettingsDialog,
    WindowsExperienceDialog,
    WriteModeDialog,
)
from gui.elevation import is_elevated, relaunch_elevated
from gui.icons import get_icon
from gui.settings import AppSettings, SettingsStore
from gui.worker import (
    DeviceScanThread,
    DriveBackupThread,
    IsoProbeThread,
    SecureBootAuditThread,
    WriteThread,
)
from imaging.backup import BackupResult
from imaging.containers import describe_container_image
from imaging.formatter import check_filesystem_support
from imaging.iso import ImageInfo
from imaging.writer import (
    DESTRUCTIVE_BAD_BLOCK_TOKEN,
    ImageWriter,
    WindowsCustomizeOptions,
    WriteRequest,
)
from usb.devices import UsbDevice, format_size


_LIGHT_QSS = """
QMainWindow, QWidget#centralRoot {
    background-color: #f0f0f0;
    color: #111827;
    font-size: 12px;
}
QLabel {
    background: transparent;
    color: #111827;
}
QLabel#sectionHeader {
    color: #005fb8;
    font-size: 13px;
    font-weight: 700;
    padding-top: 2px;
}
QLabel#statusText {
    color: #1f2937;
    font-size: 11px;
    font-weight: 600;
}
QLabel#elapsedText {
    color: #4b5563;
    font-size: 11px;
}
QLineEdit, QComboBox, QSpinBox {
    background-color: #ffffff;
    color: #111827;
    border: 1px solid #c2c5cc;
    border-radius: 3px;
    padding: 3px 6px;
    min-height: 22px;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus {
    border: 1px solid #0067c0;
}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled {
    background-color: #e5e7eb;
    color: #6b7280;
}
QPushButton {
    background-color: #fdfdfd;
    color: #111827;
    border: 1px solid #b8bcc4;
    border-radius: 3px;
    padding: 4px 12px;
    min-height: 22px;
}
QPushButton:hover {
    background-color: #e5f1fb;
    border-color: #0078d7;
}
QPushButton:pressed {
    background-color: #cce4f7;
}
QPushButton:disabled {
    background-color: #e5e7eb;
    color: #9ca3af;
    border-color: #d1d5db;
}
QPushButton#primaryBtn {
    font-weight: 600;
}
QPushButton#expanderBtn {
    background: transparent;
    border: none;
    color: #1f2937;
    text-align: left;
    padding: 2px 0px;
    min-height: 18px;
    font-size: 11.5px;
}
QPushButton#expanderBtn:hover {
    color: #005fb8;
    background: transparent;
}
QToolButton {
    background-color: #fdfdfd;
    border: 1px solid #b8bcc4;
    border-radius: 3px;
    padding: 3px;
}
QToolButton:hover {
    background-color: #e5f1fb;
    border-color: #0078d7;
}
QToolButton:disabled {
    background-color: #e5e7eb;
    border-color: #d1d5db;
}
QToolButton#toolbarIconBtn {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 3px;
}
QToolButton#toolbarIconBtn:hover {
    background-color: #e5f1fb;
    border-color: #99c9ef;
}
QProgressBar {
    background-color: #e6e6e6;
    border: 1px solid #bcbcbc;
    border-radius: 2px;
    text-align: center;
    color: #111827;
    font-size: 11px;
    min-height: 18px;
    max-height: 18px;
}
QProgressBar::chunk {
    background-color: #06b025;
}
QFrame#statusWell {
    background-color: #e8e8e8;
    border: 1px solid #d0d0d0;
    border-radius: 2px;
}
QFrame#hLine {
    color: #d4d4d4;
}
QCheckBox {
    spacing: 6px;
}
"""

_DARK_QSS = """
QMainWindow, QWidget#centralRoot {
    background-color: #1e222a;
    color: #e5e7eb;
    font-size: 12px;
}
QLabel {
    background: transparent;
    color: #e5e7eb;
}
QLabel#sectionHeader {
    color: #60a5fa;
    font-size: 13px;
    font-weight: 700;
    padding-top: 2px;
}
QLabel#statusText {
    color: #f3f4f6;
    font-size: 11px;
    font-weight: 600;
}
QLabel#elapsedText {
    color: #9ca3af;
    font-size: 11px;
}
QLineEdit, QComboBox, QSpinBox {
    background-color: #2b303b;
    color: #f3f4f6;
    border: 1px solid #434a59;
    border-radius: 3px;
    padding: 3px 6px;
    min-height: 22px;
}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus {
    border: 1px solid #60a5fa;
}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled {
    background-color: #252932;
    color: #6b7280;
}
QPushButton {
    background-color: #2d333f;
    color: #f3f4f6;
    border: 1px solid #4b5563;
    border-radius: 3px;
    padding: 4px 12px;
    min-height: 22px;
}
QPushButton:hover {
    background-color: #374151;
    border-color: #60a5fa;
}
QPushButton:disabled {
    background-color: #252932;
    color: #6b7280;
    border-color: #374151;
}
QPushButton#primaryBtn {
    font-weight: 600;
}
QPushButton#expanderBtn {
    background: transparent;
    border: none;
    color: #d1d5db;
    text-align: left;
    padding: 2px 0px;
    min-height: 18px;
    font-size: 11.5px;
}
QPushButton#expanderBtn:hover {
    color: #60a5fa;
    background: transparent;
}
QToolButton {
    background-color: #2d333f;
    border: 1px solid #4b5563;
    border-radius: 3px;
    padding: 3px;
}
QToolButton:hover {
    background-color: #374151;
    border-color: #60a5fa;
}
QToolButton:disabled {
    background-color: #252932;
    border-color: #374151;
}
QToolButton#toolbarIconBtn {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 3px;
}
QToolButton#toolbarIconBtn:hover {
    background-color: #374151;
    border-color: #60a5fa;
}
QProgressBar {
    background-color: #2b303b;
    border: 1px solid #434a59;
    border-radius: 2px;
    text-align: center;
    color: #f3f4f6;
    font-size: 11px;
    min-height: 18px;
    max-height: 18px;
}
QProgressBar::chunk {
    background-color: #16a34a;
}
QFrame#statusWell {
    background-color: #252932;
    border: 1px solid #374151;
    border-radius: 2px;
}
QFrame#hLine {
    color: #374151;
}
"""

_SUPPORTED_EXTS = (".iso", ".img", ".dd", ".bin", ".gz", ".xz", ".bz2", ".zst", ".zip", ".vhd", ".vhdx", ".ffu", ".wim", ".esd", ".7z")

_CLUSTER_SIZES = [
    ("4096 bytes (Default)", 4096),
    ("512 bytes", 512),
    ("1024 bytes", 1024),
    ("2048 bytes", 2048),
    ("8192 bytes", 8192),
    ("16 kilobytes", 16384),
    ("32 kilobytes", 32768),
    ("64 kilobytes", 65536),
]

_FILESYSTEMS = [
    ("FAT32 (Default)", "FAT32"),
    ("Large FAT32", "Large FAT32"),
    ("FAT", "FAT"),
    ("NTFS", "NTFS"),
    ("exFAT", "exFAT"),
    ("UDF", "UDF"),
    ("ReFS", "ReFS"),
    ("ext4", "ext4"),
    ("ext3", "ext3"),
    ("ext2", "ext2"),
]


class MainWindow(QMainWindow):
    """SmartBoot PyQt6 main window."""

    def __init__(self, app_root: Path, preset: dict | None = None, auto_scan: bool = True) -> None:
        super().__init__()
        self.app_root = app_root
        self._writer = ImageWriter(BootloaderInstaller(app_root))
        self._cancel = threading.Event()
        self._closing = False
        self._pending_close = False
        self._scan_thread: DeviceScanThread | None = None
        self._probe_thread: IsoProbeThread | None = None
        self._write_thread: WriteThread | None = None
        self._backup_thread: DriveBackupThread | None = None
        self._audit_thread: SecureBootAuditThread | None = None

        self._settings_store = SettingsStore()
        self._settings: AppSettings = self._settings_store.load()
        self._devices: list[UsbDevice] = []
        self._recent_images: list[Path] = [Path(p) for p in self._settings.recent_images if p]
        self._selected_image: Path | None = None
        self._image_info: ImageInfo | None = None
        self._last_image_sha256: str = ""
        self._container_summary: str = ""
        self._secureboot_revoked_reports: list = []
        self._secureboot_warning_dismissed: bool = False
        self._dark_mode = self._settings.dark_mode
        self._expand_advanced_default = self._settings.expand_advanced
        self._op_start_ts: float | None = None
        self._force_wue = False
        self._force_zero_wipe = False

        preset = preset or {}
        self._preset_device_id = preset.get("device")
        self._autostart = bool(preset.get("autostart"))

        self._log_dialog = LogDialog(self, diagnostics_provider=self._build_diagnostics)

        self.setAcceptDrops(True)
        self.setWindowTitle("SmartBoot 2.0")
        self.setWindowIcon(get_icon("app_logo", 32))
        self.setMinimumWidth(420)
        self.resize(435, 575)

        self._build_ui()
        self._restore_settings()
        self._bind_shortcuts()
        self._apply_theme()
        self._refresh_os_capabilities()
        self._sync_boot_controls()

        if preset.get("image"):
            self._load_image(Path(str(preset["image"])))
        scheme = preset.get("scheme")
        if scheme:
            idx = self.scheme_combo.findData(scheme)
            if idx >= 0:
                self.scheme_combo.setCurrentIndex(idx)

        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.timeout.connect(self._tick_elapsed)

        if auto_scan:
            self.refresh_devices()

    # ------------------------------------------------------------------
    # Drag & Drop
    # ------------------------------------------------------------------

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            urls = event.mimeData().urls()
            if urls and urls[0].toLocalFile().lower().endswith(_SUPPORTED_EXTS):
                event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        urls = event.mimeData().urls()
        if urls:
            p = Path(urls[0].toLocalFile())
            if p.suffix.lower() in _SUPPORTED_EXTS:
                self._load_image(p)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root_widget = QWidget()
        root_widget.setObjectName("centralRoot")
        self.setCentralWidget(root_widget)

        outer = QVBoxLayout(root_widget)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(6)

        # ==================== DRIVE PROPERTIES ====================
        self._hdr_drive = self._section_label("Drive Properties")
        outer.addWidget(self._hdr_drive)

        # Device
        self._lbl_device = QLabel("Device")
        outer.addWidget(self._lbl_device)
        dev_row = QHBoxLayout()
        dev_row.setSpacing(4)
        self.device_combo = QComboBox()
        self.device_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.device_combo.currentIndexChanged.connect(self._on_device_changed)

        self.refresh_button = QToolButton()
        self.refresh_button.setFixedSize(26, 26)
        self.refresh_button.setToolTip("Refresh USB device list")
        self.refresh_button.clicked.connect(self.refresh_devices)

        self.save_vhd_button = QToolButton()
        self.save_vhd_button.setFixedSize(26, 26)
        self.save_vhd_button.setToolTip("Save drive to an image file (.vhd / .vhd.gz / .img / .img.gz)")
        self.save_vhd_button.clicked.connect(self._save_device_image)

        dev_row.addWidget(self.device_combo, 1)
        dev_row.addWidget(self.refresh_button)
        dev_row.addWidget(self.save_vhd_button)
        outer.addLayout(dev_row)

        # Boot selection + SELECT split button + # Checksums button
        self._lbl_boot = QLabel("Boot selection")
        outer.addWidget(self._lbl_boot)
        boot_row = QHBoxLayout()
        boot_row.setSpacing(4)
        self.boot_combo = QComboBox()
        self.boot_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.boot_combo.addItem("Disk or ISO image (Please select)", "iso")
        self.boot_combo.addItem("FreeDOS", "freedos")
        self.boot_combo.addItem("MS-DOS", "msdos")
        self.boot_combo.addItem("Syslinux 4.07", "syslinux4")
        self.boot_combo.addItem("Syslinux 6.04", "syslinux")
        self.boot_combo.addItem("GRUB 2.06", "grub2")
        self.boot_combo.addItem("GRUB4DOS", "grub4dos")
        self.boot_combo.addItem("ReactOS", "reactos")
        self.boot_combo.addItem("UEFI Shell", "uefi_shell")
        self.boot_combo.addItem("Non bootable", "non_bootable")
        self.boot_combo.currentIndexChanged.connect(self._on_boot_selection_changed)

        # Split SELECT button with history/checksum dropdown
        select_group = QHBoxLayout()
        select_group.setSpacing(0)
        self.select_button = QPushButton("SELECT")
        self.select_button.setFixedWidth(74)
        self.select_button.clicked.connect(self.browse_image)

        self.select_menu_btn = QToolButton()
        self.select_menu_btn.setText("▾")
        self.select_menu_btn.setFixedSize(20, 26)
        self.select_menu_btn.setToolTip("Recent images & checksums")
        self.select_menu_btn.clicked.connect(self._show_select_menu)
        select_group.addWidget(self.select_button)
        select_group.addWidget(self.select_menu_btn)

        self.checksum_button = QToolButton()
        self.checksum_button.setFixedSize(26, 26)
        self.checksum_button.setToolTip("Compute image checksums (MD5, SHA1, SHA256, SHA512)")
        self.checksum_button.setEnabled(False)
        self.checksum_button.clicked.connect(self._open_checksums)

        boot_row.addWidget(self.boot_combo, 1)
        boot_row.addLayout(select_group)
        boot_row.addWidget(self.checksum_button)
        outer.addLayout(boot_row)

        # Contextual Row 1: Image option (Windows ISO)
        self.image_option_container = QWidget()
        img_opt_lay = QVBoxLayout(self.image_option_container)
        img_opt_lay.setContentsMargins(0, 0, 0, 0)
        img_opt_lay.setSpacing(3)
        self._lbl_image_opt = QLabel("Image option")
        img_opt_lay.addWidget(self._lbl_image_opt)
        self.image_option_combo = QComboBox()
        self.image_option_combo.addItem("Standard Windows installation", "Standard Windows installation")
        self.image_option_combo.addItem("Windows To Go", "Windows To Go")
        img_opt_lay.addWidget(self.image_option_combo)
        self.image_option_container.setVisible(False)
        outer.addWidget(self.image_option_container)

        # Contextual Row 2: Persistent partition size (Linux Live ISO)
        self.persist_container = QWidget()
        p_lay = QVBoxLayout(self.persist_container)
        p_lay.setContentsMargins(0, 0, 0, 0)
        p_lay.setSpacing(3)
        self._lbl_persist = QLabel("Persistent partition size")
        p_lay.addWidget(self._lbl_persist)
        p_ctrl = QHBoxLayout()
        p_ctrl.setSpacing(6)
        self.persist_slider = QSlider(Qt.Orientation.Horizontal)
        self.persist_slider.setRange(0, 16)
        self.persist_slider.setValue(0)
        self.persist_spin = QSpinBox()
        self.persist_spin.setRange(0, 16)
        self.persist_spin.setSuffix(" GB")
        self.persist_spin.setFixedWidth(74)
        self.persist_slider.valueChanged.connect(self.persist_spin.setValue)
        self.persist_spin.valueChanged.connect(self.persist_slider.setValue)
        p_ctrl.addWidget(self.persist_slider, 1)
        p_ctrl.addWidget(self.persist_spin)
        p_lay.addLayout(p_ctrl)
        self.persist_container.setVisible(False)
        outer.addWidget(self.persist_container)

        # 2-Column Grid: Partition scheme | Target system
        pt_grid = QGridLayout()
        pt_grid.setHorizontalSpacing(10)
        pt_grid.setVerticalSpacing(3)
        self._lbl_scheme = QLabel("Partition scheme")
        self._lbl_target = QLabel("Target system")
        pt_grid.addWidget(self._lbl_scheme, 0, 0)
        pt_grid.addWidget(self._lbl_target, 0, 1)

        self.scheme_combo = QComboBox()
        self.scheme_combo.addItem("MBR", "mbr")
        self.scheme_combo.addItem("GPT", "gpt")
        self.scheme_combo.addItem("Automatic", "auto")
        self.scheme_combo.setCurrentIndex(2)
        self.scheme_combo.currentIndexChanged.connect(self._on_scheme_changed)

        self.target_combo = QComboBox()
        self.target_combo.addItem("BIOS (or UEFI-CSM)", "BIOS (or UEFI-CSM)")
        self.target_combo.addItem("UEFI (non CSM)", "UEFI (non CSM)")
        self.target_combo.addItem("BIOS or UEFI", "BIOS or UEFI")

        pt_grid.addWidget(self.scheme_combo, 1, 0)
        pt_grid.addWidget(self.target_combo, 1, 1)
        pt_grid.setColumnStretch(0, 1)
        pt_grid.setColumnStretch(1, 1)
        outer.addLayout(pt_grid)

        # Collapsible: Advanced drive properties
        self.adv_drive_toggle = QPushButton("▸  Show advanced drive properties")
        self.adv_drive_toggle.setObjectName("expanderBtn")
        self.adv_drive_toggle.setCheckable(True)
        self.adv_drive_toggle.toggled.connect(self._toggle_adv_drive)
        outer.addWidget(self.adv_drive_toggle)

        self.adv_drive_panel = QWidget()
        ad_lay = QVBoxLayout(self.adv_drive_panel)
        ad_lay.setContentsMargins(14, 0, 0, 4)
        ad_lay.setSpacing(4)

        self.chk_usb_hdd = QCheckBox("List USB Hard Drives")
        self.chk_usb_hdd.toggled.connect(self.refresh_devices)
        self.chk_old_bios = QCheckBox("Add fixes for old BIOSes (extra partition, align, etc.)")

        mbr_row = QHBoxLayout()
        self.chk_smartboot_mbr = QCheckBox("Use SmartBoot MBR with BIOS ID")
        self.chk_smartboot_mbr.setChecked(True)
        self.bios_id_combo = QComboBox()
        self.bios_id_combo.addItem("0x80 (Default)", "0x80")
        self.bios_id_combo.addItem("0x81 (2nd HDD)", "0x81")
        self.bios_id_combo.addItem("0x82 (3rd HDD)", "0x82")
        self.chk_smartboot_mbr.toggled.connect(self.bios_id_combo.setEnabled)
        mbr_row.addWidget(self.chk_smartboot_mbr)
        mbr_row.addWidget(self.bios_id_combo, 1)

        ad_lay.addWidget(self.chk_usb_hdd)
        ad_lay.addWidget(self.chk_old_bios)
        ad_lay.addLayout(mbr_row)
        self.adv_drive_panel.setVisible(False)
        outer.addWidget(self.adv_drive_panel)

        outer.addWidget(self._hline())

        # ==================== FORMAT OPTIONS ====================
        self._hdr_format = self._section_label("Format Options")
        outer.addWidget(self._hdr_format)

        self._lbl_label = QLabel("Volume label")
        outer.addWidget(self._lbl_label)
        self.volume_label_edit = QLineEdit("SMARTBOOT")
        self.volume_label_edit.setMaxLength(32)
        outer.addWidget(self.volume_label_edit)

        fs_grid = QGridLayout()
        fs_grid.setHorizontalSpacing(10)
        fs_grid.setVerticalSpacing(3)
        self._lbl_fs = QLabel("File system")
        self._lbl_cluster = QLabel("Cluster size")
        fs_grid.addWidget(self._lbl_fs, 0, 0)
        fs_grid.addWidget(self._lbl_cluster, 0, 1)

        self.fs_combo = QComboBox()
        for label, val in _FILESYSTEMS:
            self.fs_combo.addItem(label, val)
        self.fs_combo.currentIndexChanged.connect(self._on_fs_changed)

        self.cluster_combo = QComboBox()
        for label, val in _CLUSTER_SIZES:
            self.cluster_combo.addItem(label, val)

        fs_grid.addWidget(self.fs_combo, 1, 0)
        fs_grid.addWidget(self.cluster_combo, 1, 1)
        fs_grid.setColumnStretch(0, 1)
        fs_grid.setColumnStretch(1, 1)
        outer.addLayout(fs_grid)

        # Collapsible: Advanced format options
        self.adv_format_toggle = QPushButton("▸  Show advanced format options")
        self.adv_format_toggle.setObjectName("expanderBtn")
        self.adv_format_toggle.setCheckable(True)
        self.adv_format_toggle.toggled.connect(self._toggle_adv_format)
        outer.addWidget(self.adv_format_toggle)

        self.adv_format_panel = QWidget()
        af_lay = QVBoxLayout(self.adv_format_panel)
        af_lay.setContentsMargins(14, 0, 0, 4)
        af_lay.setSpacing(4)

        self.chk_quick_format = QCheckBox("Quick format")
        self.chk_quick_format.setChecked(True)
        self.chk_extended_label = QCheckBox("Create extended label and icon files")
        self.chk_extended_label.setChecked(True)
        self.chk_verify = QCheckBox("Verify written files against source (SHA-256 / DD compare)")
        self.chk_verify.setToolTip(
            "Compares raw DD bytes (both uncompressed and compressed streams via streaming SHA-256 read-back) "
            "or SHA-256 digests against the source ISO manifest when available."
        )

        bb_row = QHBoxLayout()
        self.chk_bad_blocks = QCheckBox("Check device for bad blocks (read-only by default)")
        self.bad_passes_combo = QComboBox()
        for p in (1, 2, 3, 4):
            self.bad_passes_combo.addItem(f"{p} pass" if p == 1 else f"{p} passes", p)
        self.bad_mode_combo = QComboBox()
        self.bad_mode_combo.addItem("Read-only scan (Safe)", "read_only")
        self.bad_mode_combo.addItem("Destructive write test (Erases all data)", "destructive_write")
        self.bad_mode_combo.setToolTip(
            "Read-only checks readable sectors safely. Destructive write test overwrites every sector and cannot restore original data."
        )
        self.bad_passes_combo.setEnabled(False)
        self.bad_mode_combo.setEnabled(False)
        self.chk_bad_blocks.toggled.connect(self.bad_passes_combo.setEnabled)
        self.chk_bad_blocks.toggled.connect(self.bad_mode_combo.setEnabled)
        bb_row.addWidget(self.chk_bad_blocks)
        bb_row.addWidget(self.bad_passes_combo)
        bb_row.addWidget(self.bad_mode_combo, 1)

        af_lay.addWidget(self.chk_quick_format)
        af_lay.addWidget(self.chk_extended_label)
        af_lay.addWidget(self.chk_verify)
        af_lay.addLayout(bb_row)
        self.adv_format_panel.setVisible(False)
        outer.addWidget(self.adv_format_panel)

        outer.addWidget(self._hline())

        # ==================== STATUS ====================
        self._hdr_status = self._section_label("Status")
        outer.addWidget(self._hdr_status)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        outer.addWidget(self.progress)

        status_well = QFrame()
        status_well.setObjectName("statusWell")
        sw_lay = QHBoxLayout(status_well)
        sw_lay.setContentsMargins(8, 3, 8, 3)

        self.status_label = QLabel("READY")
        self.status_label.setObjectName("statusText")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.elapsed_label = QLabel("00:00:00")
        self.elapsed_label.setObjectName("elapsedText")
        mono = QFont("Monospace", 8)
        mono.setStyleHint(QFont.StyleHint.TypeWriter)
        self.elapsed_label.setFont(mono)

        sw_lay.addWidget(QLabel(""), 1)
        sw_lay.addWidget(self.status_label, 4)
        sw_lay.addWidget(self.elapsed_label, 1, Qt.AlignmentFlag.AlignRight)
        outer.addWidget(status_well)

        # Contextual Secure Boot / DBX / SBAT warning banner (hidden until revocation detected)
        self.security_banner = QFrame()
        self.security_banner.setObjectName("securityBanner")
        sb_lay = QHBoxLayout(self.security_banner)
        sb_lay.setContentsMargins(8, 5, 8, 5)
        sb_lay.setSpacing(6)
        self.security_banner_label = QLabel("")
        self.security_banner_label.setWordWrap(True)
        self.security_inspect_btn = QPushButton("Inspect…")
        self.security_inspect_btn.setFixedWidth(72)
        self.security_inspect_btn.clicked.connect(
            lambda: SecureBootAuditDialog(self, initial_target=self._selected_image).exec()
        )
        self.security_dismiss_btn = QPushButton("Dismiss")
        self.security_dismiss_btn.setFixedWidth(68)
        self.security_dismiss_btn.clicked.connect(self._dismiss_security_banner)
        sb_lay.addWidget(self.security_banner_label, 1)
        sb_lay.addWidget(self.security_inspect_btn)
        sb_lay.addWidget(self.security_dismiss_btn)
        self.security_banner.setVisible(False)
        outer.addWidget(self.security_banner)

        outer.addStretch(1)

        # ==================== BOTTOM BAR (Icons + START / CLOSE) ====================
        bottom = QHBoxLayout()
        bottom.setSpacing(4)

        self.settings_btn = self._toolbar_btn("Application settings")
        self.settings_btn.clicked.connect(self._open_settings)

        self.about_btn = self._toolbar_btn("About SmartBoot")
        self.about_btn.clicked.connect(
            lambda: AboutDialog(self, on_open_bootloader_status=self._open_bootloader_status).exec()
        )

        self.boot_status_btn = self._toolbar_btn("Bootloader & UEFI:NTFS status")
        self.boot_status_btn.clicked.connect(self._open_bootloader_status)

        self.log_btn = self._toolbar_btn("Show log")
        self.log_btn.clicked.connect(self._toggle_log)

        bottom.addWidget(self.settings_btn)
        bottom.addWidget(self.about_btn)
        bottom.addWidget(self.boot_status_btn)
        bottom.addWidget(self.log_btn)
        bottom.addStretch(1)

        self.start_button = QPushButton("START")
        self.start_button.setObjectName("primaryBtn")
        self.start_button.setMinimumWidth(84)
        self.start_button.clicked.connect(self.start)

        self.close_button = QPushButton("CLOSE")
        self.close_button.setMinimumWidth(84)
        self.close_button.clicked.connect(self._on_close_or_cancel)

        bottom.addWidget(self.start_button)
        bottom.addWidget(self.close_button)
        outer.addLayout(bottom)

    @staticmethod
    def _section_label(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("sectionHeader")
        return lbl

    @staticmethod
    def _hline() -> QFrame:
        line = QFrame()
        line.setObjectName("hLine")
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Sunken)
        return line

    @staticmethod
    def _toolbar_btn(tooltip: str) -> QToolButton:
        btn = QToolButton()
        btn.setObjectName("toolbarIconBtn")
        btn.setFixedSize(28, 28)
        btn.setIconSize(QSize(17, 17))
        btn.setToolTip(tooltip)
        return btn

    def _apply_theme(self) -> None:
        self.setStyleSheet(_DARK_QSS if self._dark_mode else _LIGHT_QSS)
        icon_color = "#cbd5e1" if self._dark_mode else "#334155"
        self.refresh_button.setIcon(get_icon("refresh", 16, icon_color))
        self.save_vhd_button.setIcon(get_icon("save", 16, icon_color))
        self.checksum_button.setIcon(get_icon("hash", 16, icon_color))
        self.settings_btn.setIcon(get_icon("settings", 17, icon_color))
        self.about_btn.setIcon(get_icon("info", 17, icon_color))
        self.boot_status_btn.setIcon(get_icon("shield", 17, icon_color))
        self.log_btn.setIcon(get_icon("log", 17, icon_color))

    # ------------------------------------------------------------------
    # Collapsible panels & control state synchronization
    # ------------------------------------------------------------------

    def _toggle_adv_drive(self, checked: bool) -> None:
        self.adv_drive_panel.setVisible(checked)
        self.adv_drive_toggle.setText(
            "▾  Hide advanced drive properties" if checked else "▸  Show advanced drive properties"
        )
        self._fit_window_height()

    def _toggle_adv_format(self, checked: bool) -> None:
        self.adv_format_panel.setVisible(checked)
        self.adv_format_toggle.setText(
            "▾  Hide advanced format options" if checked else "▸  Show advanced format options"
        )
        self._fit_window_height()

    def _fit_window_height(self) -> None:
        if not self._closing:
            QTimer.singleShot(0, self._apply_fitted_height)

    def _apply_fitted_height(self) -> None:
        if not self._closing:
            self.resize(self.width(), max(540, self.sizeHint().height()))

    def _on_boot_selection_changed(self) -> None:
        self._sync_boot_controls()

    def _on_device_changed(self) -> None:
        dev = self._selected_device()
        self.save_vhd_button.setEnabled(dev is not None and not self._write_running())
        if dev is not None:
            self.device_combo.setToolTip(dev.detail_summary())
        else:
            self.device_combo.setToolTip("")
        if dev and self._image_info and self._image_info.persistence_capable:
            max_gb = max(1, min(32, int(dev.size / (1024 ** 3)) - 4)) if dev.size else 16
            self.persist_slider.setRange(0, max_gb)
            self.persist_spin.setRange(0, max_gb)

    def _on_scheme_changed(self) -> None:
        scheme = str(self.scheme_combo.currentData())
        if scheme == "gpt":
            idx = self.target_combo.findData("UEFI (non CSM)")
            if idx >= 0:
                self.target_combo.setCurrentIndex(idx)
        elif scheme == "mbr":
            idx = self.target_combo.findData("BIOS (or UEFI-CSM)")
            if idx >= 0:
                self.target_combo.setCurrentIndex(idx)

    def _on_fs_changed(self) -> None:
        fs = str(self.fs_combo.currentData())
        cleaned = re.sub(r'[\\/:*?"<>|]+', "_", self.volume_label_edit.text().strip() or "SMARTBOOT")
        if fs in ("FAT", "FAT32", "Large FAT32"):
            self.volume_label_edit.setMaxLength(11)
            self.volume_label_edit.setText(cleaned.upper()[:11])
        elif fs == "exFAT":
            self.volume_label_edit.setMaxLength(15)
            self.volume_label_edit.setText(cleaned[:15])
        elif fs in ("ext2", "ext3", "ext4"):
            self.volume_label_edit.setMaxLength(16)
            self.volume_label_edit.setText(cleaned[:16])
        else:
            self.volume_label_edit.setMaxLength(32)
            self.volume_label_edit.setText(cleaned[:32])

    def _sync_boot_controls(self) -> None:
        boot_sel = str(self.boot_combo.currentData())
        is_iso = boot_sel == "iso"
        is_non_boot = boot_sel == "non_bootable"

        self.select_button.setEnabled(is_iso and not self._write_running())
        self.select_menu_btn.setEnabled(is_iso and not self._write_running())
        self.checksum_button.setEnabled(is_iso and self._selected_image is not None and not self._write_running())

        self.scheme_combo.setEnabled(not is_non_boot and not self._write_running())
        self.target_combo.setEnabled(not is_non_boot and not self._write_running())

        has_win = bool(is_iso and self._image_info and self._image_info.looks_like_windows)
        has_pers = bool(is_iso and self._image_info and self._image_info.persistence_capable)
        self.image_option_container.setVisible(has_win)
        self.persist_container.setVisible(has_pers)
        self._fit_window_height()

    @staticmethod
    def _set_combo_item_enabled(combo: QComboBox, index: int, enabled: bool, tooltip: str = "") -> None:
        model = combo.model()
        if isinstance(model, QStandardItemModel):
            item = model.item(index)
            if item is not None:
                flags = item.flags()
                if enabled:
                    flags |= Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                else:
                    flags &= ~(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                item.setFlags(flags)
                item.setToolTip(tooltip)
                return
        combo.setItemData(index, tooltip, Qt.ItemDataRole.ToolTipRole)

    def _refresh_os_capabilities(self, platform_override: str | None = None) -> None:
        """Disable unsupported filesystems and boot modes for the active OS with clear tooltips."""
        has_uefi_ntfs = self._writer.installer.has_verified_uefi_ntfs()
        first_enabled_fs = -1
        for i in range(self.fs_combo.count()):
            fs_val = str(self.fs_combo.itemData(i) or "")
            ok, reason = check_filesystem_support(fs_val, platform_override=platform_override)
            tip = reason
            if ok and fs_val == "NTFS" and not has_uefi_ntfs:
                tip = (
                    "Supported for MBR/BIOS or UEFI systems with native NTFS drivers. "
                    "Verified UEFI:NTFS chainloader is not bundled; FAT32 with .swm splitting is recommended for GPT/UEFI Windows."
                )
            self._set_combo_item_enabled(self.fs_combo, i, ok, tip)
            if ok and first_enabled_fs < 0:
                first_enabled_fs = i

        cur_fs_idx = self.fs_combo.currentIndex()
        if cur_fs_idx >= 0:
            cur_fs_val = str(self.fs_combo.itemData(cur_fs_idx) or "")
            cur_ok, cur_reason = check_filesystem_support(cur_fs_val, platform_override=platform_override)
            if not cur_ok and first_enabled_fs >= 0:
                fat_idx = self.fs_combo.findData("FAT32")
                if fat_idx >= 0 and check_filesystem_support("FAT32", platform_override=platform_override)[0]:
                    self.fs_combo.setCurrentIndex(fat_idx)
                else:
                    self.fs_combo.setCurrentIndex(first_enabled_fs)
                self._append_log(f"Auto-switched filesystem from {cur_fs_val}: {cur_reason}")

        first_enabled_boot = -1
        for i in range(self.boot_combo.count()):
            boot_val = str(self.boot_combo.itemData(i) or "")
            ok, reason = self._writer.installer.check_boot_mode_support(boot_val)
            self._set_combo_item_enabled(self.boot_combo, i, ok, reason)
            if ok and first_enabled_boot < 0:
                first_enabled_boot = i

        cur_boot_idx = self.boot_combo.currentIndex()
        if cur_boot_idx >= 0:
            cur_boot_val = str(self.boot_combo.itemData(cur_boot_idx) or "")
            cur_ok, cur_reason = self._writer.installer.check_boot_mode_support(cur_boot_val)
            if not cur_ok and first_enabled_boot >= 0:
                self.boot_combo.setCurrentIndex(first_enabled_boot)
                self._append_log(f"Auto-switched boot mode from {cur_boot_val}: {cur_reason}")

    # ------------------------------------------------------------------
    # Device refresh & Save image
    # ------------------------------------------------------------------

    def refresh_devices(self) -> None:
        if self._scan_thread and self._scan_thread.isRunning():
            return
        self.refresh_button.setEnabled(False)
        self._set_status("Scanning USB drives…")
        thread = DeviceScanThread(self, include_usb_hdd=self.chk_usb_hdd.isChecked())
        thread.devices_ready.connect(self._show_devices)
        thread.scan_failed.connect(self._show_scan_error)
        thread.finished.connect(lambda: self.refresh_button.setEnabled(not self._write_running()))
        thread.finished.connect(self._on_worker_finished)
        self._scan_thread = thread
        thread.start()

    def _show_devices(self, devices: list[UsbDevice]) -> None:
        self._devices = list(devices)
        prev_id = self.device_combo.currentData()
        self.device_combo.clear()
        if not self._devices:
            self.device_combo.addItem("No USB drive detected", None)
            self.save_vhd_button.setEnabled(False)
            self._set_status("READY")
            return
        for idx, dev in enumerate(self._devices):
            self.device_combo.addItem(dev.label(), dev.device_id)
            self.device_combo.setItemData(idx, dev.detail_summary(), Qt.ItemDataRole.ToolTipRole)
        restore_id = self._preset_device_id or prev_id
        if restore_id:
            idx = self.device_combo.findData(restore_id)
            if idx >= 0:
                self.device_combo.setCurrentIndex(idx)
            self._preset_device_id = None
        sel = self._selected_device()
        self.device_combo.setToolTip(sel.detail_summary() if sel else "")
        self.save_vhd_button.setEnabled(True)
        self._set_status(f"READY — {len(self._devices)} USB drive(s) found")
        if self._autostart and self._selected_device() is not None:
            self._autostart = False
            QTimer.singleShot(0, self.start)

    def _show_scan_error(self, message: str) -> None:
        self._devices = []
        self.device_combo.clear()
        self.device_combo.addItem("USB scan failed", None)
        self.save_vhd_button.setEnabled(False)
        self._append_log(f"USB scan error: {message}")
        self._set_status("USB scan failed")

    def _save_device_image(self) -> None:
        if self._write_running():
            return
        dev = self._selected_device()
        if dev is None:
            return
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", dev.description or "usb_backup").strip("_") or "usb_backup"
        dest, selected_filter = QFileDialog.getSaveFileName(
            self,
            "Save USB drive to image",
            f"{safe_name}.vhd.gz",
            "Compressed Virtual Hard Disk (*.vhd.gz);;Virtual Hard Disk (*.vhd);;Compressed Disk Image (*.img.gz);;Disk image (*.img);;All files (*.*)",
        )
        if not dest:
            return
        dest_path = Path(dest)
        compress_gz: bool | None = None
        if selected_filter.startswith("Compressed ") and not dest_path.name.lower().endswith(".gz"):
            dest_path = dest_path.with_name(f"{dest_path.name}.gz")
            compress_gz = True

        self._cancel.clear()
        self.progress.setValue(0)
        self._set_busy(True)
        self._op_start_ts = time.monotonic()
        self._elapsed_timer.start(1000)
        self._set_status("Backing up drive…")
        self._append_log(f"Starting drive backup: {dev.device_id} -> {dest_path}")

        thread = DriveBackupThread(
            dev,
            dest_path,
            cancel=self._cancel,
            compress_gz=compress_gz,
            write_sha256_sidecar=True,
            parent=self,
        )
        thread.progress.connect(self._on_backup_progress)
        thread.message.connect(self._append_log)
        thread.completed.connect(self._on_backup_completed)
        thread.failed.connect(self._on_backup_failed)
        thread.finished.connect(self._on_worker_finished)
        self._backup_thread = thread
        thread.start()

    def _on_backup_progress(self, pct: int, status: str) -> None:
        self.progress.setValue(pct)
        self._set_status(status)

    def _on_backup_completed(self, result: BackupResult) -> None:
        self._elapsed_timer.stop()
        self._set_busy(False)
        self.progress.setValue(100)
        self._set_status("READY")
        self._last_image_sha256 = result.sha256
        if not self._pending_close and not self._closing:
            sidecar_note = f"\nSHA-256 sidecar: {result.checksum_file.name}" if result.checksum_file else ""
            QMessageBox.information(
                self,
                "SmartBoot",
                f"Backup saved to:\n{result.dest_path}\n\n"
                f"SHA-256: {result.sha256}{sidecar_note}",
            )

    def _on_backup_failed(self, message: str) -> None:
        self._elapsed_timer.stop()
        self._set_busy(False)
        self._append_log(f"Drive backup stopped: {message}")
        self._set_status(message)
        if not self._pending_close and not self._closing:
            QMessageBox.warning(self, "Backup", message)

    # ------------------------------------------------------------------
    # Image selection & probing
    # ------------------------------------------------------------------

    def browse_image(self) -> None:
        start_dir = self._settings.last_iso_dir if (self._settings.last_iso_dir and os.path.isdir(self._settings.last_iso_dir)) else str(Path.home())
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select disk or ISO image",
            start_dir,
            "Disk images (*.iso *.img *.dd *.bin *.gz *.xz *.bz2 *.zst *.zip *.vhd *.vhdx *.ffu *.wim *.esd *.7z);;All files (*.*)",
        )
        if path:
            p = Path(path)
            self._settings.last_iso_dir = str(p.parent)
            self._load_image(p)

    def _show_select_menu(self) -> None:
        menu = QMenu(self)
        sel_act = QAction("Select disk or ISO image…", self)
        sel_act.triggered.connect(self.browse_image)
        menu.addAction(sel_act)

        dl_act = QAction("Download image online (incl. Windows Fido)…", self)
        dl_act.triggered.connect(self._open_download_dialog)
        menu.addAction(dl_act)

        audit_act = QAction("Secure Boot / DBX / SBAT audit…", self)
        audit_act.triggered.connect(
            lambda: SecureBootAuditDialog(self, initial_target=self._selected_image).exec()
        )
        menu.addAction(audit_act)

        if self._recent_images:
            menu.addSeparator()
            for img_path in self._recent_images[:8]:
                act = QAction(img_path.name, self)
                act.setToolTip(str(img_path))
                act.triggered.connect(lambda _, p=img_path: self._load_image(p))
                menu.addAction(act)

        if self._selected_image is not None:
            menu.addSeparator()
            hash_act = QAction("Compute checksums (#)…", self)
            hash_act.triggered.connect(self._open_checksums)
            menu.addAction(hash_act)

        pos = self.select_button.mapToGlobal(self.select_button.rect().bottomLeft())
        menu.exec(pos)

    def _open_download_dialog(self) -> None:
        start_dir = Path(self._settings.last_iso_dir) if (self._settings.last_iso_dir and os.path.isdir(self._settings.last_iso_dir)) else None
        dlg = DownloadIsoDialog(download_dir=start_dir, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.downloaded_path is not None:
            self._settings.last_iso_dir = str(dlg.downloaded_path.parent)
            if dlg.downloaded_sha256:
                self._last_image_sha256 = dlg.downloaded_sha256
                state = "verified" if dlg.downloaded_verified else "computed"
                self._append_log(
                    f"Downloaded {dlg.downloaded_path.name} (SHA-256 {state}: {dlg.downloaded_sha256})"
                )
            self._load_image(dlg.downloaded_path)

    def _load_image(self, path: Path) -> None:
        if not path.is_file():
            self._warn(f"Image file not found:\n{path}")
            return
        self._selected_image = path
        self._container_summary = ""
        self._secureboot_revoked_reports = []
        self._secureboot_warning_dismissed = False
        self.security_banner.setVisible(False)
        if path not in self._recent_images:
            self._recent_images.insert(0, path)
        self.boot_combo.blockSignals(True)
        self.boot_combo.setCurrentIndex(0)
        self.boot_combo.setItemText(0, f"{path.name} ({format_size(path.stat().st_size)})")
        self.boot_combo.blockSignals(False)

        self.checksum_button.setEnabled(True)
        self._set_status(f"Inspecting {path.name}…")
        self._append_log(f"Selected image: {path}")

        try:
            c_desc = describe_container_image(path)
            if c_desc:
                self._container_summary = c_desc
                self._append_log(f"Container metadata: {c_desc}")
        except Exception as exc:
            self._append_log(f"Container inspection note: {exc}")

        self._probe_thread = IsoProbeThread(path, self)
        self._probe_thread.probed.connect(self._on_image_probed)
        self._probe_thread.failed.connect(self._on_probe_failed)
        self._probe_thread.finished.connect(self._on_worker_finished)
        self._probe_thread.start()

        # Run lightweight background Secure Boot / DBX / SBAT audit for UEFI-capable images
        if path.suffix.lower() in (".iso", ".efi"):
            audit_thread = SecureBootAuditThread(path, self)
            audit_thread.audited.connect(self._on_security_audited)
            audit_thread.finished.connect(self._on_worker_finished)
            self._audit_thread = audit_thread
            audit_thread.start()

    def _on_image_probed(self, info: ImageInfo) -> None:
        self._image_info = info
        self._append_log(f"Probed {info.path.name}: {info.describe()} | Label: {info.volume_label}")

        # Auto-select scheme, target, and FS using SmartBoot heuristics
        if info.has_efi and not info.has_eltorito:
            self.scheme_combo.setCurrentIndex(self.scheme_combo.findData("gpt"))
        elif info.looks_like_windows and info.has_efi:
            self.scheme_combo.setCurrentIndex(self.scheme_combo.findData("gpt"))
        else:
            self.scheme_combo.setCurrentIndex(self.scheme_combo.findData("mbr"))

        has_uefi_ntfs = self._writer.installer.has_verified_uefi_ntfs()
        if info.looks_like_windows and info.has_large_wim and (has_uefi_ntfs or self.scheme_combo.currentData() != "gpt"):
            ntfs_idx = self.fs_combo.findData("NTFS")
            if ntfs_idx >= 0:
                self.fs_combo.setCurrentIndex(ntfs_idx)
        else:
            fat_idx = self.fs_combo.findData("FAT32")
            if fat_idx >= 0:
                self.fs_combo.setCurrentIndex(fat_idx)
            if info.looks_like_windows and info.has_large_wim and not has_uefi_ntfs:
                self._append_log(
                    "Note: UEFI:NTFS driver image is not bundled; defaulted to FAT32 (large install.wim will be split automatically)."
                )

        self.volume_label_edit.setText(info.volume_label or "SMARTBOOT")
        self._on_fs_changed()
        self._sync_boot_controls()
        if self._container_summary:
            self.boot_combo.setToolTip(self._container_summary)
            self._set_status(f"READY — {self._container_summary}")
        else:
            self.boot_combo.setToolTip(info.describe())
            self._set_status("READY")

    def _on_security_audited(self, target: Path, reports: list) -> None:
        if target != self._selected_image:
            return
        revoked = [r for r in reports if getattr(r, "dbx_revoked", False) or getattr(r, "sbat_status", "") == "revoked"]
        self._secureboot_revoked_reports = revoked
        if not revoked:
            self.security_banner.setVisible(False)
            return
        names = ", ".join(Path(r.path).name for r in revoked[:2])
        extra = f" (+{len(revoked) - 2} more)" if len(revoked) > 2 else ""
        msg = f"Secure Boot warning: {len(revoked)} revoked bootloader(s) detected ({names}{extra})."
        self.security_banner_label.setText(msg)
        self.security_banner.setStyleSheet(
            "QFrame#securityBanner { background-color: #fef3c7; border: 1px solid #d97706; border-radius: 3px; }"
            "QLabel { color: #78350f; font-size: 11px; font-weight: 600; }"
        )
        self.security_banner.setVisible(True)
        self._append_log(msg)

    def _dismiss_security_banner(self) -> None:
        self._secureboot_warning_dismissed = True
        self.security_banner.setVisible(False)
        self._append_log("Secure Boot warning banner dismissed by user (may continue write).")

    def _on_probe_failed(self, err: str) -> None:
        self._image_info = None
        self._append_log(f"Probe failed: {err}")
        self._set_status("READY")
        self._sync_boot_controls()

    def _open_checksums(self) -> None:
        if self._selected_image is None:
            return
        ChecksumDialog(self._selected_image, self).exec()

    # ------------------------------------------------------------------
    # Start / Cancel / Write orchestration
    # ------------------------------------------------------------------

    def start(self) -> None:
        boot_sel = str(self.boot_combo.currentData())
        device = self._selected_device()

        if boot_sel == "iso":
            if self._selected_image is None:
                self._warn("Please select a Disk or ISO image first.")
                return
            if not self._selected_image.is_file():
                self._warn("The selected image file no longer exists.")
                return
        if device is None:
            self._warn("No USB drive selected.")
            return

        supported, unsupported_reason = self._writer.installer.check_boot_mode_support(boot_sel)
        if not supported:
            self._warn(f"Selected boot mode is unavailable on this host:\n\n{unsupported_reason}")
            return

        scheme_val = str(self.scheme_combo.currentData())
        fs_val = str(self.fs_combo.currentData())
        fs_ok, fs_reason = check_filesystem_support(fs_val)
        if not fs_ok:
            self._warn(f"Selected filesystem is unavailable on this host:\n\n{fs_reason}")
            return
        has_verified_uefi_ntfs = self._writer.installer.has_verified_uefi_ntfs()
        if boot_sel == "iso" and fs_val == "NTFS" and scheme_val == "gpt" and not has_verified_uefi_ntfs:
            ntfs_ans = QMessageBox.warning(
                self,
                "UEFI:NTFS Not Bundled",
                "SmartBoot does not bundle a verified UEFI NTFS driver/chainloader image.\n\n"
                "GPT + NTFS drives may not boot on UEFI systems without native NTFS firmware support. "
                "Using FAT32 (with automatic install.wim splitting) is recommended.\n\n"
                "Continue with plain NTFS anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ntfs_ans != QMessageBox.StandardButton.Yes:
                return

        if (
            boot_sel == "iso"
            and self._secureboot_revoked_reports
            and not self._secureboot_warning_dismissed
        ):
            sb_box = QMessageBox(self)
            sb_box.setIcon(QMessageBox.Icon.Warning)
            sb_box.setWindowTitle("Secure Boot Revocation Warning")
            sb_box.setText(
                f"Detected {len(self._secureboot_revoked_reports)} EFI bootloader(s) flagged as "
                "revoked by UEFI DBX or SBAT policy.\n\n"
                "This drive may fail to boot on systems with Secure Boot enabled. You can inspect "
                "the audit report or continue anyway."
            )
            inspect_btn = sb_box.addButton("Inspect Audit…", QMessageBox.ButtonRole.HelpRole)
            cont_btn = sb_box.addButton("Continue Anyway", QMessageBox.ButtonRole.AcceptRole)
            sb_box.addButton(QMessageBox.StandardButton.Cancel)
            sb_box.exec()
            clicked = sb_box.clickedButton()
            if clicked == inspect_btn:
                SecureBootAuditDialog(self, initial_target=self._selected_image).exec()
                return
            if clicked != cont_btn:
                return
            self._secureboot_warning_dismissed = True
            self.security_banner.setVisible(False)

        if sys.platform == "win32" and not is_elevated():
            answer = QMessageBox.question(
                self,
                "Administrator rights needed",
                "Writing to a USB drive requires administrator rights.\n\n"
                "Restart SmartBoot as administrator and continue?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            args = ["--device", device.device_id, "--scheme", str(self.scheme_combo.currentData()), "--autostart"]
            if self._selected_image is not None:
                args = ["--image", str(self._selected_image), *args]
            if relaunch_elevated(args):
                self.close()
            else:
                self._warn("Could not restart SmartBoot as administrator.")
            return

        write_mode = "iso"
        if boot_sel == "iso" and self._image_info and self._image_info.is_hybrid:
            dlg = WriteModeDialog(self._selected_image.name, self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            write_mode = dlg.selected_mode()

        win_custom = WindowsCustomizeOptions()
        if boot_sel == "iso" and write_mode == "iso" and ((self._image_info and self._image_info.looks_like_windows) or self._force_wue):
            wue = WindowsExperienceDialog(self)
            if wue.exec() != QDialog.DialogCode.Accepted:
                return
            win_custom = wue.get_options()

        bad_block_mode = str(self.bad_mode_combo.currentData() or "read_only")
        bad_block_desc = ""
        if self.chk_bad_blocks.isChecked():
            passes = int(self.bad_passes_combo.currentData() or 1)
            bad_block_desc = f"{passes} pass(es), {'DESTRUCTIVE write' if bad_block_mode == 'destructive_write' else 'Read-only (Safe)'}"

        source_summary = (
            self._selected_image.name if (boot_sel == "iso" and self._selected_image is not None) else boot_sel
        )
        confirm_dlg = DestructiveWriteConfirmDialog(
            device,
            source_summary=source_summary,
            scheme=scheme_val,
            target_system=str(self.target_combo.currentData()),
            filesystem=fs_val,
            volume_label=self.volume_label_edit.text().strip() or "SMARTBOOT",
            write_mode=write_mode,
            verify_after_write=self.chk_verify.isChecked(),
            bad_block_desc=bad_block_desc,
            parent=self,
        )
        if confirm_dlg.exec() != QDialog.DialogCode.Accepted:
            return

        bad_block_mode = str(self.bad_mode_combo.currentData() or "read_only")
        bad_block_confirm = ""
        if self.chk_bad_blocks.isChecked() and bad_block_mode == "destructive_write":
            bb_answer = QMessageBox.critical(
                self,
                "Confirm Destructive Bad-Block Write Test",
                f"You selected the DESTRUCTIVE write-read-verify test on '{device.label()}'.\n\n"
                "This test overwrites every sector on the device with test patterns. "
                "Original sector contents are permanently destroyed and CANNOT be restored.\n\n"
                "Do you want to proceed with the destructive write test?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if bb_answer != QMessageBox.StandardButton.Yes:
                return
            bad_block_confirm = DESTRUCTIVE_BAD_BLOCK_TOKEN

        self._cancel.clear()
        self.progress.setValue(0)
        self._set_busy(True)
        self._op_start_ts = time.monotonic()
        self._elapsed_timer.start(1000)
        self._set_status("Writing image…")

        image_path = self._selected_image or Path(".")
        request = WriteRequest(
            image=image_path,
            device=device,
            scheme=scheme_val,
            boot_selection=boot_sel,
            target_system=str(self.target_combo.currentData()),
            filesystem=fs_val,
            volume_label=self.volume_label_edit.text().strip() or "SMARTBOOT",
            cluster_size=self.cluster_combo.currentData(),
            quick_format=self.chk_quick_format.isChecked(),
            extended_label_icon=self.chk_extended_label.isChecked(),
            bad_block_check=self.chk_bad_blocks.isChecked(),
            bad_block_passes=int(self.bad_passes_combo.currentData() or 1),
            bad_block_mode=bad_block_mode,
            bad_block_destructive_confirm=bad_block_confirm,
            write_mode=write_mode,
            windows_image_option=str(self.image_option_combo.currentData() or "Standard Windows installation"),
            windows_customize=win_custom,
            persistent_size_mb=int(self.persist_spin.value()) * 1024 if self.persist_container.isVisible() else 0,
            fix_old_bios=self.chk_old_bios.isChecked(),
            use_smartboot_mbr=self.chk_smartboot_mbr.isChecked(),
            smartboot_mbr_bios_id=str(self.bios_id_combo.currentData() or "0x80"),
            verify_after_write=self.chk_verify.isChecked(),
            uefi_ntfs_helper=(fs_val == "NTFS" and scheme_val == "gpt" and has_verified_uefi_ntfs),
            force_zero_wipe=self._force_zero_wipe,
        )

        thread = WriteThread(self._writer, request, self._cancel, self)
        thread.progress.connect(self._on_write_progress)
        thread.message.connect(self._append_log)
        thread.finished_with.connect(self._finish_write)
        thread.finished.connect(self._on_worker_finished)
        self._write_thread = thread
        thread.start()

    def _on_write_progress(self, pct: int) -> None:
        self.progress.setValue(pct)
        self._set_status(f"Working… {pct}%")

    def _on_close_or_cancel(self) -> None:
        if self._write_running():
            self._cancel.set()
            self.close_button.setEnabled(False)
            self._set_status("Cancelling…")
        else:
            self.close()

    def _finish_write(self, ok: bool, message: str) -> None:
        self._elapsed_timer.stop()
        self._set_busy(False)
        self._append_log(message)
        if ok:
            self.progress.setValue(100)
            self._set_status("READY")
        else:
            self._set_status(message)
            if not self._pending_close and not self._closing:
                QMessageBox.warning(self, "SmartBoot", message)

    # ------------------------------------------------------------------
    # Toolbar dialogs & helpers
    # ------------------------------------------------------------------

    def _open_settings(self) -> None:
        dlg = SettingsDialog(self._dark_mode, self._expand_advanced_default, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._dark_mode = bool(dlg.theme_combo.currentData())
            self._expand_advanced_default = dlg.expand_chk.isChecked()
            self._apply_theme()
            if self._expand_advanced_default:
                self.adv_drive_toggle.setChecked(True)
                self.adv_format_toggle.setChecked(True)

    def _open_bootloader_status(self) -> None:
        BootloaderStatusDialog(self._writer.installer, self).exec()

    def _build_diagnostics(self) -> dict:
        dev = self._selected_device()
        return {
            "selected_device": dev.detail_summary() if dev is not None else None,
            "selected_image": str(self._selected_image) if self._selected_image is not None else None,
            "last_image_sha256": self._last_image_sha256 or None,
            "scheme": str(self.scheme_combo.currentData()),
            "target_system": str(self.target_combo.currentData()),
            "filesystem": str(self.fs_combo.currentData()),
            "boot_selection": str(self.boot_combo.currentData()),
            "in_process_formatters": ["FAT32", "ext2"],
            "container_support": ["ISO9660", "VHD", "VHDX", "WIM/ESD", "FFU", "7z", "gz/bz2/xz/zst/zip"],
            "pki_audit_available": True,
            "offline_bundle": self._writer.installer.offline_bundle_status(),
            "bootloader_report": self._writer.installer.verify_provenance_report(),
        }

    def _toggle_log(self) -> None:
        if self._log_dialog.isVisible():
            self._log_dialog.hide()
        else:
            self._log_dialog.show()
            self._log_dialog.raise_()
            self._log_dialog.activateWindow()

    def _tick_elapsed(self) -> None:
        if self._op_start_ts is None:
            return
        secs = int(time.monotonic() - self._op_start_ts)
        h, rem = divmod(secs, 3600)
        m, s = divmod(rem, 60)
        self.elapsed_label.setText(f"{h:02d}:{m:02d}:{s:02d}")

    def _set_status(self, text: str) -> None:
        self.status_label.setText(text)

    def _append_log(self, message: str) -> None:
        self._log_dialog.append_line(message)

    def _selected_device(self) -> UsbDevice | None:
        device_id = self.device_combo.currentData()
        for dev in self._devices:
            if dev.device_id == device_id:
                return dev
        return None

    def _set_busy(self, busy: bool) -> None:
        self.start_button.setEnabled(not busy)
        self.close_button.setText("CANCEL" if busy else "CLOSE")
        self.close_button.setEnabled(True)
        for w in (
            self.device_combo,
            self.refresh_button,
            self.save_vhd_button,
            self.boot_combo,
            self.select_button,
            self.select_menu_btn,
            self.checksum_button,
            self.image_option_combo,
            self.persist_slider,
            self.persist_spin,
            self.scheme_combo,
            self.target_combo,
            self.volume_label_edit,
            self.fs_combo,
            self.cluster_combo,
            self.adv_drive_panel,
            self.adv_format_panel,
            self.chk_verify,
        ):
            w.setEnabled(not busy)
        if not busy:
            self._sync_boot_controls()

    def _bind_shortcuts(self) -> None:
        QShortcut(QKeySequence("Ctrl+O"), self, activated=self.browse_image)
        QShortcut(QKeySequence("Ctrl+L"), self, activated=self._toggle_log)
        QShortcut(QKeySequence("F5"), self, activated=self.refresh_devices)
        QShortcut(QKeySequence("Alt+F"), self, activated=self._cheat_force_large_fat32)
        QShortcut(QKeySequence("Alt+E"), self, activated=self._cheat_dual_bios_uefi)
        QShortcut(QKeySequence("Alt+B"), self, activated=self._cheat_toggle_bad_blocks)
        QShortcut(QKeySequence("Alt+W"), self, activated=self._cheat_force_wue)
        QShortcut(QKeySequence("Alt+Z"), self, activated=self._cheat_toggle_zero_wipe)

    def _cheat_force_large_fat32(self) -> None:
        idx = self.fs_combo.findData("Large FAT32")
        if idx >= 0:
            self.fs_combo.setCurrentIndex(idx)
            self._append_log("Cheat Mode (Alt+F): Selected Large FAT32.")

    def _cheat_dual_bios_uefi(self) -> None:
        idx = self.target_combo.findData("BIOS or UEFI")
        if idx >= 0:
            self.target_combo.setCurrentIndex(idx)
            self._append_log("Cheat Mode (Alt+E): Enabled BIOS or UEFI dual target.")

    def _cheat_toggle_bad_blocks(self) -> None:
        new_state = not self.chk_bad_blocks.isChecked()
        self.chk_bad_blocks.setChecked(new_state)
        if new_state:
            idx = self.bad_passes_combo.findData(4)
            if idx >= 0:
                self.bad_passes_combo.setCurrentIndex(idx)
        self._append_log(f"Cheat Mode (Alt+B): 4-pass bad-block scan {'enabled' if new_state else 'disabled'}.")

    def _cheat_force_wue(self) -> None:
        self._force_wue = not self._force_wue
        self._append_log(f"Cheat Mode (Alt+W): Forced Windows User Experience dialog {'enabled' if self._force_wue else 'disabled'}.")

    def _cheat_toggle_zero_wipe(self) -> None:
        self._force_zero_wipe = not self._force_zero_wipe
        self._append_log(f"Cheat Mode (Alt+Z): Pre-format MBR/GPT zero wipe {'enabled' if self._force_zero_wipe else 'disabled'}.")

    def _restore_settings(self) -> None:
        self.chk_usb_hdd.blockSignals(True)
        self.chk_usb_hdd.setChecked(self._settings.list_usb_hdd)
        self.chk_usb_hdd.blockSignals(False)
        self.chk_quick_format.setChecked(self._settings.quick_format)
        self.chk_extended_label.setChecked(self._settings.extended_label_icon)
        self.chk_verify.setChecked(self._settings.verify_after_write)
        self.chk_old_bios.setChecked(self._settings.fix_old_bios)
        self.chk_smartboot_mbr.setChecked(self._settings.use_smartboot_mbr)
        idx = self.bios_id_combo.findData(self._settings.smartboot_mbr_bios_id)
        if idx >= 0:
            self.bios_id_combo.setCurrentIndex(idx)
        if self._expand_advanced_default:
            self.adv_drive_toggle.setChecked(True)
            self.adv_format_toggle.setChecked(True)

    def _save_settings(self) -> None:
        self._settings.dark_mode = self._dark_mode
        self._settings.expand_advanced = self._expand_advanced_default
        self._settings.list_usb_hdd = self.chk_usb_hdd.isChecked()
        self._settings.quick_format = self.chk_quick_format.isChecked()
        self._settings.extended_label_icon = self.chk_extended_label.isChecked()
        self._settings.verify_after_write = self.chk_verify.isChecked()
        self._settings.fix_old_bios = self.chk_old_bios.isChecked()
        self._settings.use_smartboot_mbr = self.chk_smartboot_mbr.isChecked()
        self._settings.smartboot_mbr_bios_id = str(self.bios_id_combo.currentData() or "0x80")
        self._settings.recent_images = [str(p) for p in self._recent_images[:10]]
        self._settings_store.save(self._settings)

    def _write_running(self) -> bool:
        write_busy = self._write_thread is not None and self._write_thread.isRunning()
        backup_busy = self._backup_thread is not None and self._backup_thread.isRunning()
        return write_busy or backup_busy

    def _warn(self, message: str) -> None:
        QMessageBox.warning(self, "SmartBoot", message)

    def _active_threads(self) -> list:
        active = []
        for attr in ("_scan_thread", "_probe_thread", "_audit_thread", "_write_thread", "_backup_thread"):
            thread = getattr(self, attr, None)
            if thread is not None and thread.isRunning():
                active.append(thread)
        return active

    def _on_worker_finished(self) -> None:
        if self._pending_close and not self._active_threads():
            QTimer.singleShot(0, self.close)

    def closeEvent(self, event) -> None:
        self._cancel.set()
        # Allow quick read-only background workers to wind down cooperatively without force-termination
        for attr in ("_scan_thread", "_probe_thread", "_audit_thread"):
            thread = getattr(self, attr, None)
            if thread is not None and thread.isRunning():
                thread.wait(250)

        if self._active_threads():
            # SB-13: Never force-terminate active write/disk threads; keep UI in a controlled wait state
            self._pending_close = True
            self.start_button.setEnabled(False)
            self.close_button.setEnabled(False)
            self._set_status("Cancelling — waiting for disk operation to finish safely…")
            event.ignore()
            return

        self._closing = True
        self._elapsed_timer.stop()
        self._log_dialog.close()
        self._save_settings()
        for attr in ("_scan_thread", "_probe_thread", "_audit_thread", "_write_thread", "_backup_thread"):
            setattr(self, attr, None)
        super().closeEvent(event)


def run(app_root: Path, preset: dict | None = None) -> int:
    app = QApplication([])
    app.setApplicationName("SmartBoot")
    app.setStyle("Fusion")
    window = MainWindow(app_root, preset)
    window.show()
    return app.exec()
