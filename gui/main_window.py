"""
SmartBoot Main Window (PyQt6) — Rufus-structured UI and full backend orchestration.
"""

from __future__ import annotations

import os
from typing import List, Optional

from PyQt6.QtCore import Qt, QSize, QTimer
from PyQt6.QtGui import QAction, QDragEnterEvent, QDropEvent, QFont
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSlider,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from core.boot_sector.manager import BootSectorManager
from core.config import AppSettings, SettingsStore
from core.disk_formatter import DiskFormatter
from core.image_writer import ImageWriter
from core.iso_manager import ISOManager
from core.models import (
    BootSelection,
    FileSystemType,
    FormatOptions,
    ISOInfo,
    PartitionScheme,
    TargetSystem,
    USBDevice,
    WindowsCustomizeOptions,
    WindowsImageOption,
    WriteJobOptions,
    WriteMode,
)
from core.usb_manager import USBManager
from core.version import __version__
from gui.dialogs import (
    AboutDialog,
    ChecksumDialog,
    LogDialog,
    WindowsExperienceDialog,
    WriteModeDialog,
)
from gui.worker import CreationWorker, DeviceRefreshWorker, IsoInspectWorker
from resources.icons import get_icon
from utils.logger import default_logger as logger


_CLUSTER_OPTIONS = [
    ("Default", None),
    ("512 bytes", 512),
    ("1024 bytes", 1024),
    ("2048 bytes", 2048),
    ("4096 bytes (Default)", 4096),
    ("8192 bytes", 8192),
    ("16 kilobytes", 16384),
    ("32 kilobytes", 32768),
    ("64 kilobytes", 65536),
]

_BOOT_SELECTIONS = [
    ("Disk or ISO image (Please select)", BootSelection.ISO_OR_IMAGE),
    ("FreeDOS", BootSelection.FREEDOS),
    ("Non bootable", BootSelection.NON_BOOTABLE),
    ("Syslinux 6.04", BootSelection.SYSLINUX),
    ("GRUB 2.06", BootSelection.GRUB2),
]


class MainWindow(QMainWindow):
    """Rufus-inspired PyQt6 main window for SmartBoot."""

    def __init__(self) -> None:
        super().__init__()
        self.setAcceptDrops(True)

        # Settings & Core managers
        self._settings_store = SettingsStore()
        self._settings: AppSettings = self._settings_store.load()
        self.usb_manager = USBManager()
        self.iso_manager = ISOManager()
        self.formatter = DiskFormatter()
        self.writer = ImageWriter()
        self.boot_manager = BootSectorManager()

        # State
        self.devices: List[USBDevice] = []
        self.selected_device: Optional[USBDevice] = None
        self.selected_iso_path: str = ""
        self.iso_info: Optional[ISOInfo] = None
        self._dark_mode: bool = self._settings.dark_mode
        self._worker: Optional[CreationWorker] = None
        self._refresh_worker: Optional[DeviceRefreshWorker] = None
        self._iso_worker: Optional[IsoInspectWorker] = None
        self._log_dialog = LogDialog(self)

        self._build_menu()
        self._build_ui()
        self._restore_settings()
        self._apply_theme()
        self._sync_boot_controls()
        self.refresh_devices()

        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._silent_poll_devices)
        self._poll_timer.start(4000)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            urls = event.mimeData().urls()
            if urls:
                p = urls[0].toLocalFile().lower()
                if p.endswith(ISOManager.SUPPORTED_EXTENSIONS):
                    event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        urls = event.mimeData().urls()
        if urls:
            path = urls[0].toLocalFile()
            if path.lower().endswith(ISOManager.SUPPORTED_EXTENSIONS):
                self._load_iso(path)

    # ------------------------------------------------------------------
    # Menu bar
    # ------------------------------------------------------------------

    def _build_menu(self) -> None:
        mb = self.menuBar()
        file_menu = mb.addMenu("&File")
        open_act = QAction("&Select ISO or Image…", self)
        open_act.setShortcut("Ctrl+O")
        open_act.triggered.connect(self._browse_iso)
        file_menu.addAction(open_act)

        self._recent_menu = file_menu.addMenu("&Recent Images")
        self._populate_recent_menu()
        file_menu.addSeparator()

        quit_act = QAction("&Close", self)
        quit_act.setShortcut("Ctrl+Q")
        quit_act.triggered.connect(self.close)
        file_menu.addAction(quit_act)

        tools_menu = mb.addMenu("&Tools")
        ref_act = QAction("&Refresh Devices", self)
        ref_act.setShortcut("F5")
        ref_act.triggered.connect(self.refresh_devices)
        tools_menu.addAction(ref_act)

        hash_act = QAction("Compute &Checksums…", self)
        hash_act.triggered.connect(self._open_checksum_dialog)
        tools_menu.addAction(hash_act)

        log_act = QAction("Show &Log Window", self)
        log_act.setShortcut("Ctrl+L")
        log_act.triggered.connect(self._show_log_dialog)
        tools_menu.addAction(log_act)

        view_menu = mb.addMenu("&View")
        self._theme_action = QAction(
            "Switch to &Light Mode" if self._dark_mode else "Switch to &Dark Mode",
            self,
        )
        self._theme_action.triggered.connect(self._toggle_theme)
        view_menu.addAction(self._theme_action)

        help_menu = mb.addMenu("&Help")
        about_act = QAction("&About SmartBoot", self)
        about_act.triggered.connect(lambda: AboutDialog(self).exec())
        help_menu.addAction(about_act)

    def _populate_recent_menu(self) -> None:
        self._recent_menu.clear()
        history = self.iso_manager.get_history()
        if not history:
            empty = QAction("(No recent images)", self)
            empty.setEnabled(False)
            self._recent_menu.addAction(empty)
            return
        for item in history:
            path = item.get("path", "")
            name = item.get("filename", os.path.basename(path))
            act = QAction(name, self)
            act.setToolTip(path)
            act.triggered.connect(lambda _, p=path: self._load_iso(p))
            self._recent_menu.addAction(act)
        self._recent_menu.addSeparator()
        clr = QAction("Clear History", self)
        clr.triggered.connect(self._clear_history)
        self._recent_menu.addAction(clr)

    def _clear_history(self) -> None:
        self.iso_manager.clear_history()
        self._populate_recent_menu()

    # ------------------------------------------------------------------
    # Rufus-structured UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.setWindowTitle(f"SmartBoot {__version__}")
        self.setWindowIcon(get_icon("app_logo", 32))
        self.setMinimumSize(460, 620)
        self.resize(520, 730)

        central = QWidget()
        root = QVBoxLayout(central)
        root.setSpacing(8)
        root.setContentsMargins(12, 10, 12, 10)

        root.addWidget(self._build_header())
        root.addWidget(self._build_drive_properties_group())
        root.addWidget(self._build_format_options_group())
        root.addWidget(self._build_status_group())
        root.addLayout(self._build_bottom_bar())

        self.setCentralWidget(central)

    def _build_header(self) -> QWidget:
        w = QWidget()
        row = QHBoxLayout(w)
        row.setContentsMargins(0, 0, 0, 2)

        logo = QLabel()
        logo.setPixmap(get_icon("app_logo", 30).pixmap(30, 30))

        title = QLabel("SmartBoot")
        title.setObjectName("headerTitle")
        title.setFont(QFont("Sans", 15, QFont.Weight.Bold))

        ver = QLabel(f"v{__version__}")
        ver.setObjectName("versionBadge")

        row.addWidget(logo)
        row.addSpacing(6)
        row.addWidget(title)
        row.addWidget(ver)
        row.addStretch()

        self._theme_btn = QToolButton()
        self._theme_btn.setIcon(get_icon("light_mode" if self._dark_mode else "dark_mode", 20))
        self._theme_btn.setIconSize(QSize(20, 20))
        self._theme_btn.setToolTip("Toggle Dark / Light Theme")
        self._theme_btn.clicked.connect(self._toggle_theme)
        row.addWidget(self._theme_btn)
        return w

    def _build_drive_properties_group(self) -> QGroupBox:
        grp = QGroupBox("Drive Properties")
        grp.setObjectName("rufusGroup")
        vbox = QVBoxLayout(grp)
        vbox.setSpacing(6)

        vbox.addWidget(QLabel("Device"))
        dev_row = QHBoxLayout()
        self.device_combo = QComboBox()
        self.device_combo.currentIndexChanged.connect(self._on_device_changed)

        self.refresh_btn = QToolButton()
        self.refresh_btn.setIcon(get_icon("refresh", 18))
        self.refresh_btn.setToolTip("Refresh USB Devices (F5)")
        self.refresh_btn.setFixedSize(28, 28)
        self.refresh_btn.clicked.connect(self.refresh_devices)

        dev_row.addWidget(self.device_combo, 1)
        dev_row.addWidget(self.refresh_btn)
        vbox.addLayout(dev_row)

        self.device_warn_lbl = QLabel("")
        self.device_warn_lbl.setObjectName("warnLabel")
        self.device_warn_lbl.setWordWrap(True)
        self.device_warn_lbl.setVisible(False)
        vbox.addWidget(self.device_warn_lbl)

        vbox.addWidget(QLabel("Boot selection"))
        boot_row = QHBoxLayout()
        self.boot_combo = QComboBox()
        for label, val in _BOOT_SELECTIONS:
            self.boot_combo.addItem(label, val)
        self.boot_combo.currentIndexChanged.connect(self._sync_boot_controls)

        self.select_btn = QPushButton("SELECT")
        self.select_btn.setFixedWidth(82)
        self.select_btn.clicked.connect(self._browse_iso)

        self.checksum_btn = QToolButton()
        self.checksum_btn.setIcon(get_icon("checksum", 18))
        self.checksum_btn.setToolTip("Compute image checksums (MD5, SHA1, SHA256, SHA512)")
        self.checksum_btn.setFixedSize(28, 28)
        self.checksum_btn.setEnabled(False)
        self.checksum_btn.clicked.connect(self._open_checksum_dialog)

        boot_row.addWidget(self.boot_combo, 1)
        boot_row.addWidget(self.select_btn)
        boot_row.addWidget(self.checksum_btn)
        vbox.addLayout(boot_row)

        self.iso_summary_lbl = QLabel("Drag & drop an ISO/IMG file anywhere or click SELECT.")
        self.iso_summary_lbl.setObjectName("mutedLabel")
        self.iso_summary_lbl.setWordWrap(True)
        vbox.addWidget(self.iso_summary_lbl)

        # Dynamic Image option row (Windows ISOs)
        self.win_opt_widget = QWidget()
        win_opt_lay = QVBoxLayout(self.win_opt_widget)
        win_opt_lay.setContentsMargins(0, 0, 0, 0)
        win_opt_lay.setSpacing(3)
        win_opt_lay.addWidget(QLabel("Image option"))
        self.win_opt_combo = QComboBox()
        for opt in WindowsImageOption:
            self.win_opt_combo.addItem(opt.value, opt)
        win_opt_lay.addWidget(self.win_opt_combo)
        self.win_opt_widget.setVisible(False)
        vbox.addWidget(self.win_opt_widget)

        # Dynamic Persistent partition size row (Linux Live ISOs)
        self.persist_widget = QWidget()
        pers_lay = QVBoxLayout(self.persist_widget)
        pers_lay.setContentsMargins(0, 0, 0, 0)
        pers_lay.setSpacing(3)
        pers_lay.addWidget(QLabel("Persistent partition size"))
        pers_row = QHBoxLayout()
        self.persist_slider = QSlider(Qt.Orientation.Horizontal)
        self.persist_slider.setRange(0, 32768)
        self.persist_slider.setSingleStep(256)
        self.persist_spin = QSpinBox()
        self.persist_spin.setRange(0, 32768)
        self.persist_spin.setSuffix(" MB")
        self.persist_spin.setSpecialValueText("0 (No persistence)")
        self.persist_slider.valueChanged.connect(self.persist_spin.setValue)
        self.persist_spin.valueChanged.connect(self.persist_slider.setValue)
        pers_row.addWidget(self.persist_slider, 1)
        pers_row.addWidget(self.persist_spin)
        pers_lay.addLayout(pers_row)
        self.persist_widget.setVisible(False)
        vbox.addWidget(self.persist_widget)

        # Partition scheme & Target system side-by-side
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(3)
        grid.addWidget(QLabel("Partition scheme"), 0, 0)
        grid.addWidget(QLabel("Target system"), 0, 1)

        self.scheme_combo = QComboBox()
        self.scheme_combo.addItem("MBR", PartitionScheme.MBR)
        self.scheme_combo.addItem("GPT", PartitionScheme.GPT)
        self.scheme_combo.currentIndexChanged.connect(self._on_scheme_changed)

        self.target_combo = QComboBox()
        self.target_combo.addItem(TargetSystem.BIOS.value, TargetSystem.BIOS)
        self.target_combo.addItem(TargetSystem.UEFI.value, TargetSystem.UEFI)
        self.target_combo.addItem(TargetSystem.DUAL.value, TargetSystem.DUAL)
        self.target_combo.currentIndexChanged.connect(self._on_target_changed)

        grid.addWidget(self.scheme_combo, 1, 0)
        grid.addWidget(self.target_combo, 1, 1)
        vbox.addLayout(grid)

        # Collapsible Advanced Drive Properties
        self.adv_drive_toggle = QPushButton("▸ Show advanced drive properties")
        self.adv_drive_toggle.setObjectName("expanderBtn")
        self.adv_drive_toggle.setCheckable(True)
        self.adv_drive_toggle.toggled.connect(self._toggle_adv_drive)
        vbox.addWidget(self.adv_drive_toggle)

        self.adv_drive_panel = QWidget()
        adv_d_lay = QVBoxLayout(self.adv_drive_panel)
        adv_d_lay.setContentsMargins(12, 2, 0, 2)
        adv_d_lay.setSpacing(4)

        self.list_hdd_chk = QCheckBox("List USB Hard Drives")
        self.list_hdd_chk.toggled.connect(self._on_list_hdd_toggled)
        self.fix_old_bios_chk = QCheckBox("Add fixes for old BIOSes (extra partition, align, etc.)")

        bios_id_row = QHBoxLayout()
        self.use_rufus_mbr_chk = QCheckBox("Use Rufus MBR with BIOS ID:")
        self.use_rufus_mbr_chk.setChecked(True)
        self.bios_id_combo = QComboBox()
        self.bios_id_combo.addItems(["0x80 (Default)", "0x81", "0x82"])
        self.use_rufus_mbr_chk.toggled.connect(self.bios_id_combo.setEnabled)
        bios_id_row.addWidget(self.use_rufus_mbr_chk)
        bios_id_row.addWidget(self.bios_id_combo)
        bios_id_row.addStretch()

        adv_d_lay.addWidget(self.list_hdd_chk)
        adv_d_lay.addWidget(self.fix_old_bios_chk)
        adv_d_lay.addLayout(bios_id_row)
        self.adv_drive_panel.setVisible(False)
        vbox.addWidget(self.adv_drive_panel)

        return grp

    def _build_format_options_group(self) -> QGroupBox:
        grp = QGroupBox("Format Options")
        grp.setObjectName("rufusGroup")
        vbox = QVBoxLayout(grp)
        vbox.setSpacing(6)

        vbox.addWidget(QLabel("Volume label"))
        self.label_edit = QLineEdit("SMARTBOOT")
        self.label_edit.setMaxLength(32)
        vbox.addWidget(self.label_edit)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(3)
        grid.addWidget(QLabel("File system"), 0, 0)
        grid.addWidget(QLabel("Cluster size"), 0, 1)

        self.fs_combo = QComboBox()
        self._populate_filesystems()

        self.cluster_combo = QComboBox()
        for text, val in _CLUSTER_OPTIONS:
            self.cluster_combo.addItem(text, val)

        grid.addWidget(self.fs_combo, 1, 0)
        grid.addWidget(self.cluster_combo, 1, 1)
        vbox.addLayout(grid)

        self.adv_fmt_toggle = QPushButton("▸ Show advanced format options")
        self.adv_fmt_toggle.setObjectName("expanderBtn")
        self.adv_fmt_toggle.setCheckable(True)
        self.adv_fmt_toggle.toggled.connect(self._toggle_adv_format)
        vbox.addWidget(self.adv_fmt_toggle)

        self.adv_fmt_panel = QWidget()
        adv_f_lay = QVBoxLayout(self.adv_fmt_panel)
        adv_f_lay.setContentsMargins(12, 2, 0, 2)
        adv_f_lay.setSpacing(4)

        self.quick_fmt_chk = QCheckBox("Quick format")
        self.quick_fmt_chk.setChecked(True)
        self.ext_label_chk = QCheckBox("Create extended label and icon files")
        self.ext_label_chk.setChecked(True)
        self.verify_chk = QCheckBox("Verify written files after creation")

        bb_row = QHBoxLayout()
        self.bad_block_chk = QCheckBox("Check device for bad blocks:")
        self.bb_passes_combo = QComboBox()
        self.bb_passes_combo.addItem("1 Pass", 1)
        self.bb_passes_combo.addItem("2 Passes", 2)
        self.bb_passes_combo.addItem("3 Passes", 3)
        self.bb_passes_combo.addItem("4 Passes", 4)
        self.bb_passes_combo.setEnabled(False)
        self.bad_block_chk.toggled.connect(self.bb_passes_combo.setEnabled)
        bb_row.addWidget(self.bad_block_chk)
        bb_row.addWidget(self.bb_passes_combo)
        bb_row.addStretch()

        adv_f_lay.addWidget(self.quick_fmt_chk)
        adv_f_lay.addWidget(self.ext_label_chk)
        adv_f_lay.addWidget(self.verify_chk)
        adv_f_lay.addLayout(bb_row)
        self.adv_fmt_panel.setVisible(False)
        vbox.addWidget(self.adv_fmt_panel)

        return grp

    def _build_status_group(self) -> QGroupBox:
        grp = QGroupBox("Status")
        grp.setObjectName("rufusGroup")
        vbox = QVBoxLayout(grp)
        vbox.setSpacing(5)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("READY")
        self.progress_bar.setMinimumHeight(24)
        vbox.addWidget(self.progress_bar)

        self.status_lbl = QLabel("READY")
        self.status_lbl.setObjectName("statusText")
        self.status_lbl.setWordWrap(True)
        vbox.addWidget(self.status_lbl)

        return grp

    def _build_bottom_bar(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(6)

        self.log_btn = QToolButton()
        self.log_btn.setIcon(get_icon("log", 18))
        self.log_btn.setToolTip("Show Application Log (Ctrl+L)")
        self.log_btn.setFixedSize(32, 32)
        self.log_btn.clicked.connect(self._show_log_dialog)

        self.about_btn = QToolButton()
        self.about_btn.setIcon(get_icon("about", 18))
        self.about_btn.setToolTip("About SmartBoot")
        self.about_btn.setFixedSize(32, 32)
        self.about_btn.clicked.connect(lambda: AboutDialog(self).exec())

        row.addWidget(self.log_btn)
        row.addWidget(self.about_btn)
        row.addStretch()

        self.start_btn = QPushButton("START")
        self.start_btn.setObjectName("startBtn")
        self.start_btn.setMinimumSize(105, 32)
        self.start_btn.setEnabled(False)
        self.start_btn.clicked.connect(self._on_start)

        self.close_btn = QPushButton("CLOSE")
        self.close_btn.setMinimumSize(90, 32)
        self.close_btn.clicked.connect(self._on_close_or_cancel)

        row.addWidget(self.start_btn)
        row.addWidget(self.close_btn)
        return row

    # ------------------------------------------------------------------
    # Settings persistence
    # ------------------------------------------------------------------

    def _restore_settings(self) -> None:
        self.list_hdd_chk.blockSignals(True)
        self.list_hdd_chk.setChecked(self._settings.list_usb_hdd)
        self.list_hdd_chk.blockSignals(False)

        self.fix_old_bios_chk.setChecked(self._settings.fix_old_bios)
        self.use_rufus_mbr_chk.setChecked(self._settings.use_rufus_mbr)
        self.bios_id_combo.setEnabled(self._settings.use_rufus_mbr)
        for i in range(self.bios_id_combo.count()):
            if self.bios_id_combo.itemText(i).startswith(self._settings.rufus_mbr_bios_id):
                self.bios_id_combo.setCurrentIndex(i)
                break

        self.quick_fmt_chk.setChecked(self._settings.quick_format)
        self.ext_label_chk.setChecked(self._settings.extended_label_icon)
        self.verify_chk.setChecked(self._settings.verify_after_write)

    def _save_settings(self) -> None:
        self._settings.dark_mode = self._dark_mode
        self._settings.list_usb_hdd = self.list_hdd_chk.isChecked()
        self._settings.fix_old_bios = self.fix_old_bios_chk.isChecked()
        self._settings.use_rufus_mbr = self.use_rufus_mbr_chk.isChecked()
        self._settings.rufus_mbr_bios_id = self.bios_id_combo.currentText().split()[0]
        self._settings.quick_format = self.quick_fmt_chk.isChecked()
        self._settings.extended_label_icon = self.ext_label_chk.isChecked()
        self._settings.verify_after_write = self.verify_chk.isChecked()
        self._settings_store.save(self._settings)

    def _on_list_hdd_toggled(self, _: bool) -> None:
        self._save_settings()
        self.refresh_devices()

    # ------------------------------------------------------------------
    # Theme
    # ------------------------------------------------------------------

    def _toggle_theme(self) -> None:
        self._dark_mode = not self._dark_mode
        self._apply_theme()
        self._theme_btn.setIcon(get_icon("light_mode" if self._dark_mode else "dark_mode", 20))
        self._theme_action.setText(
            "Switch to &Light Mode" if self._dark_mode else "Switch to &Dark Mode"
        )
        self._save_settings()

    def _apply_theme(self) -> None:
        if self._dark_mode:
            bg, surf, txt, acc, border, muted, warn = (
                "#1e1e2e", "#282839", "#e0e4f2", "#4c8bf5", "#43465a", "#a2a8bf", "#f28b82"
            )
        else:
            bg, surf, txt, acc, border, muted, warn = (
                "#f3f4f7", "#ffffff", "#1e2330", "#1565C0", "#cfd5e2", "#5c6475", "#c62828"
            )

        self.setStyleSheet(
            f"""
            QMainWindow, QWidget {{
                background-color: {bg};
                color: {txt};
                font-family: "Segoe UI", "Ubuntu", "DejaVu Sans", sans-serif;
                font-size: 9.5pt;
            }}
            QGroupBox#rufusGroup {{
                background-color: {surf};
                border: 1px solid {border};
                border-radius: 5px;
                margin-top: 10px;
                padding: 10px 8px 8px 8px;
                font-weight: bold;
            }}
            QGroupBox#rufusGroup::title {{
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 5px;
                color: {acc};
            }}
            QLabel#headerTitle {{
                color: {acc};
            }}
            QLabel#versionBadge {{
                color: {muted};
                font-size: 8.5pt;
                padding-top: 4px;
            }}
            QLabel#mutedLabel {{
                color: {muted};
                font-size: 8.5pt;
            }}
            QLabel#warnLabel {{
                color: {warn};
                font-size: 8.5pt;
                font-weight: bold;
            }}
            QLabel#statusText {{
                color: {muted};
                font-size: 8.5pt;
            }}
            QPushButton#expanderBtn {{
                border: none;
                background: transparent;
                text-align: left;
                color: {acc};
                font-weight: 600;
                padding: 2px 0;
            }}
            QComboBox, QLineEdit, QSpinBox {{
                background-color: {surf};
                color: {txt};
                border: 1px solid {border};
                border-radius: 4px;
                padding: 4px 7px;
            }}
            QPushButton, QToolButton {{
                background-color: {surf};
                color: {txt};
                border: 1px solid {border};
                border-radius: 4px;
                padding: 4px 10px;
            }}
            QPushButton:hover, QToolButton:hover {{
                border-color: {acc};
            }}
            QPushButton#startBtn {{
                background-color: {acc};
                color: #ffffff;
                border: none;
                font-weight: bold;
            }}
            QPushButton#startBtn:disabled {{
                background-color: {border};
                color: {muted};
            }}
            QProgressBar {{
                border: 1px solid {border};
                border-radius: 4px;
                background-color: {bg};
                text-align: center;
                font-weight: bold;
            }}
            QProgressBar::chunk {{
                background-color: #2e7d32;
                border-radius: 3px;
            }}
            """
        )

    # ------------------------------------------------------------------
    # Expanders & Option synchronization
    # ------------------------------------------------------------------

    def _toggle_adv_drive(self, checked: bool) -> None:
        self.adv_drive_panel.setVisible(checked)
        self.adv_drive_toggle.setText(
            "▾ Hide advanced drive properties"
            if checked
            else "▸ Show advanced drive properties"
        )

    def _toggle_adv_format(self, checked: bool) -> None:
        self.adv_fmt_panel.setVisible(checked)
        self.adv_fmt_toggle.setText(
            "▾ Hide advanced format options"
            if checked
            else "▸ Show advanced format options"
        )

    def _on_scheme_changed(self) -> None:
        scheme = self.scheme_combo.currentData()
        target = self.target_combo.currentData()
        self.target_combo.blockSignals(True)
        if scheme == PartitionScheme.GPT and target == TargetSystem.BIOS:
            self._set_combo_by_data(self.target_combo, TargetSystem.UEFI)
        self.target_combo.blockSignals(False)
        self._populate_filesystems()

    def _on_target_changed(self) -> None:
        target = self.target_combo.currentData()
        self.scheme_combo.blockSignals(True)
        if target == TargetSystem.UEFI:
            self._set_combo_by_data(self.scheme_combo, PartitionScheme.GPT)
        elif target == TargetSystem.BIOS:
            self._set_combo_by_data(self.scheme_combo, PartitionScheme.MBR)
        self.scheme_combo.blockSignals(False)
        self._populate_filesystems()

    def _sync_boot_controls(self) -> None:
        boot_sel = self.boot_combo.currentData()
        is_iso = boot_sel == BootSelection.ISO_OR_IMAGE
        is_non_boot = boot_sel == BootSelection.NON_BOOTABLE

        self.select_btn.setEnabled(is_iso)
        self.checksum_btn.setEnabled(is_iso and bool(self.selected_iso_path))
        self.scheme_combo.setEnabled(not is_non_boot)
        self.target_combo.setEnabled(not is_non_boot)

        if boot_sel == BootSelection.FREEDOS:
            self._set_combo_by_data(self.scheme_combo, PartitionScheme.MBR)
            self._set_combo_by_data(self.target_combo, TargetSystem.BIOS)
            self.win_opt_widget.setVisible(False)
            self.persist_widget.setVisible(False)
            self.iso_summary_lbl.setText("FreeDOS bootable environment will be created.")
        elif boot_sel == BootSelection.NON_BOOTABLE:
            self.win_opt_widget.setVisible(False)
            self.persist_widget.setVisible(False)
            self.iso_summary_lbl.setText("Drive will be formatted without a bootloader.")
        elif boot_sel in (BootSelection.SYSLINUX, BootSelection.GRUB2):
            self._set_combo_by_data(self.scheme_combo, PartitionScheme.MBR)
            self.win_opt_widget.setVisible(False)
            self.persist_widget.setVisible(False)
            self.iso_summary_lbl.setText(f"{self.boot_combo.currentText()} bootloader will be installed.")
        else:
            if not self.selected_iso_path:
                self.iso_summary_lbl.setText("Drag & drop an ISO/IMG file anywhere or click SELECT.")
                self.win_opt_widget.setVisible(False)
                self.persist_widget.setVisible(False)

        self._populate_filesystems()
        self._update_start_enabled()

    def _populate_filesystems(self) -> None:
        current = self.fs_combo.currentData()
        supported = self.formatter.get_supported_filesystems()
        boot_sel = self.boot_combo.currentData()
        target = self.target_combo.currentData()

        if boot_sel == BootSelection.FREEDOS:
            filtered = [fs for fs in supported if fs in (FileSystemType.FAT32, FileSystemType.LARGE_FAT32)]
        elif target in (TargetSystem.UEFI, TargetSystem.DUAL) and boot_sel == BootSelection.ISO_OR_IMAGE:
            filtered = [
                fs
                for fs in supported
                if fs in (FileSystemType.FAT32, FileSystemType.LARGE_FAT32, FileSystemType.NTFS, FileSystemType.EXFAT)
            ]
        else:
            filtered = supported

        if not filtered:
            filtered = supported

        self.fs_combo.blockSignals(True)
        self.fs_combo.clear()
        for fs in filtered:
            self.fs_combo.addItem(fs.value, fs)
        if current in filtered:
            self._set_combo_by_data(self.fs_combo, current)
        elif FileSystemType.FAT32 in filtered:
            self._set_combo_by_data(self.fs_combo, FileSystemType.FAT32)
        self.fs_combo.blockSignals(False)

    # ------------------------------------------------------------------
    # Real Device Enumeration
    # ------------------------------------------------------------------

    def refresh_devices(self) -> None:
        prev_path = self.selected_device.device_path if self.selected_device else ""
        include_hdd = self.list_hdd_chk.isChecked() if hasattr(self, "list_hdd_chk") else False
        self.device_combo.blockSignals(True)
        self.device_combo.clear()
        self.device_combo.addItem("Scanning USB devices…")
        self.device_combo.blockSignals(False)

        self._refresh_worker = DeviceRefreshWorker(self.usb_manager, include_usb_hdd=include_hdd, parent=self)
        self._refresh_worker.devices_loaded.connect(
            lambda devs: self._on_devices_loaded(devs, prev_path)
        )
        self._refresh_worker.error.connect(self._on_device_error)
        self._refresh_worker.start()

    def _on_devices_loaded(self, devices: List[USBDevice], prev_path: str) -> None:
        self.devices = devices
        self.device_combo.blockSignals(True)
        self.device_combo.clear()
        if not devices:
            self.device_combo.addItem("No USB devices detected")
            self.selected_device = None
        else:
            sel_idx = 0
            for idx, dev in enumerate(devices):
                self.device_combo.addItem(dev.label(), dev)
                if dev.device_path == prev_path:
                    sel_idx = idx
            self.device_combo.setCurrentIndex(sel_idx)
            self.selected_device = devices[sel_idx]
        self.device_combo.blockSignals(False)
        self._update_device_warning()
        self._update_start_enabled()

    def _on_device_error(self, msg: str) -> None:
        self.devices = []
        self.selected_device = None
        self.device_combo.clear()
        self.device_combo.addItem("Unable to scan devices")
        logger.warning(f"Device scan error: {msg}")
        self._update_start_enabled()

    def _silent_poll_devices(self) -> None:
        if self._worker and self._worker.isRunning():
            return
        include_hdd = self.list_hdd_chk.isChecked()
        current = self.usb_manager.get_devices(include_usb_hdd=include_hdd)
        if [d.device_path for d in current] != [d.device_path for d in self.devices]:
            prev = self.selected_device.device_path if self.selected_device else ""
            self._on_devices_loaded(current, prev)

    def _on_device_changed(self, idx: int) -> None:
        if 0 <= idx < len(self.devices):
            self.selected_device = self.devices[idx]
        else:
            self.selected_device = None
        self._update_device_warning()
        self._update_start_enabled()

    def _update_device_warning(self) -> None:
        d = self.selected_device
        if not d:
            self.device_warn_lbl.setVisible(False)
            return
        warn = ""
        if d.write_protected:
            warn = "Write-protected media detected."
        elif d.size_warning:
            warn = d.size_warning
        if warn:
            self.device_warn_lbl.setText(warn)
            self.device_warn_lbl.setVisible(True)
        else:
            self.device_warn_lbl.setVisible(False)

    # ------------------------------------------------------------------
    # ISO / Image Selection & Analysis
    # ------------------------------------------------------------------

    def _browse_iso(self) -> None:
        start_dir = self._settings.last_iso_dir if os.path.isdir(self._settings.last_iso_dir) else ""
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select ISO or Disk Image",
            start_dir,
            "Disk Images (*.iso *.img *.bin *.raw);;All Files (*)",
        )
        if path:
            self._settings.last_iso_dir = os.path.dirname(path)
            self._save_settings()
            self._load_iso(path)

    def _load_iso(self, path: str) -> None:
        if not os.path.isfile(path):
            QMessageBox.warning(self, "File Not Found", f"Image file not found:\n{path}")
            return

        self._set_combo_by_data(self.boot_combo, BootSelection.ISO_OR_IMAGE)
        self.selected_iso_path = path
        self.checksum_btn.setEnabled(True)
        self.iso_summary_lbl.setText(f"Inspecting {os.path.basename(path)}…")

        self._iso_worker = IsoInspectWorker(self.iso_manager, path, self)
        self._iso_worker.iso_loaded.connect(self._on_iso_loaded)
        self._iso_worker.error.connect(self._on_iso_error)
        self._iso_worker.start()

    def _on_iso_loaded(self, info: ISOInfo) -> None:
        self.iso_info = info
        self.iso_manager.add_to_history(info.path)
        self._populate_recent_menu()

        flags = []
        if info.is_hybrid:
            flags.append("ISOHybrid")
        if info.is_joliet:
            flags.append("Joliet")
        if info.has_bios_boot:
            flags.append("BIOS")
        if info.has_efi_boot:
            flags.append("UEFI")
        if info.is_udf:
            flags.append("UDF")
        badge = f" [{', '.join(flags)}]" if flags else ""
        self.iso_summary_lbl.setText(
            f"{info.filename} • {info.size_display} • {info.os_type}{badge}"
        )

        self._set_combo_by_data(self.scheme_combo, info.recommended_scheme)
        self._set_combo_by_data(self.target_combo, info.recommended_target)
        self._populate_filesystems()
        self._set_combo_by_data(self.fs_combo, info.recommended_fs)
        if info.volume_label:
            self.label_edit.setText(info.volume_label[:32])

        self.win_opt_widget.setVisible(info.os_type == "Windows")
        self.persist_widget.setVisible(info.persistence_capable)
        if not info.persistence_capable:
            self.persist_spin.setValue(0)

        self._update_start_enabled()

    def _on_iso_error(self, msg: str) -> None:
        self.iso_info = None
        self.iso_summary_lbl.setText(f"Could not inspect image: {msg}")
        self._update_start_enabled()

    # ------------------------------------------------------------------
    # Start / Cancel / Progress
    # ------------------------------------------------------------------

    def _update_start_enabled(self) -> None:
        if self._worker and self._worker.isRunning():
            self.start_btn.setEnabled(False)
            return
        boot_sel = self.boot_combo.currentData()
        has_dev = self.selected_device is not None
        needs_iso = boot_sel == BootSelection.ISO_OR_IMAGE
        has_iso = bool(self.selected_iso_path and os.path.isfile(self.selected_iso_path))
        self.start_btn.setEnabled(has_dev and (not needs_iso or has_iso))

    def _on_start(self) -> None:
        dev = self.selected_device
        if not dev:
            return
        if dev.write_protected:
            QMessageBox.warning(
                self, "Write Protected", "The selected device is write-protected."
            )
            return

        boot_sel = self.boot_combo.currentData()
        write_mode = WriteMode.ISO
        win_cust = WindowsCustomizeOptions()

        if boot_sel == BootSelection.ISO_OR_IMAGE and self.iso_info:
            if self.iso_info.os_type == "Raw Image":
                write_mode = WriteMode.DD
            elif self.iso_info.is_hybrid:
                dlg = WriteModeDialog(self.iso_info.filename, self)
                if dlg.exec() != QDialog.DialogCode.Accepted:
                    return
                write_mode = dlg.selected_mode()

            if write_mode == WriteMode.ISO and self.iso_info.os_type == "Windows":
                wue = WindowsExperienceDialog(self)
                if wue.exec() != QDialog.DialogCode.Accepted:
                    return
                win_cust = wue.get_options()

        reply = QMessageBox.warning(
            self,
            "SmartBoot — Data Loss Warning",
            f"WARNING: ALL DATA ON DEVICE '{dev.friendly_name}' ({dev.size_display}) "
            f"[{dev.device_path}] WILL BE DESTROYED.\n\n"
            "To continue with this operation, click OK. To quit click CANCEL.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if reply != QMessageBox.StandardButton.Ok:
            return

        self._save_settings()
        job = self._collect_job_options(write_mode, win_cust)
        self._set_working(True)
        self._worker = CreationWorker(
            formatter=self.formatter,
            writer=self.writer,
            boot_manager=self.boot_manager,
            device=dev,
            options=job,
            parent=self,
        )
        self._worker.progress.connect(self._on_progress)
        self._worker.stage_changed.connect(self._on_stage_changed)
        self._worker.finished.connect(self._on_finished)
        self._worker.start()

    def _collect_job_options(
        self, write_mode: WriteMode, win_cust: WindowsCustomizeOptions
    ) -> WriteJobOptions:
        bios_id = self.bios_id_combo.currentText().split()[0]
        fs = self.fs_combo.currentData()
        target = self.target_combo.currentData()
        uefi_ntfs = fs == FileSystemType.NTFS and target in (
            TargetSystem.UEFI,
            TargetSystem.DUAL,
        )
        fmt = FormatOptions(
            partition_scheme=self.scheme_combo.currentData(),
            target_system=target,
            filesystem=fs,
            volume_label=self.label_edit.text().strip() or "SMARTBOOT",
            cluster_size=self.cluster_combo.currentData(),
            quick_format=self.quick_fmt_chk.isChecked(),
            extended_label_icon=self.ext_label_chk.isChecked(),
            bad_block_check=self.bad_block_chk.isChecked(),
            bad_block_passes=int(self.bb_passes_combo.currentData() or 1),
            fix_old_bios=self.fix_old_bios_chk.isChecked(),
            use_rufus_mbr=self.use_rufus_mbr_chk.isChecked(),
            rufus_mbr_bios_id=bios_id,
            uefi_ntfs_helper=uefi_ntfs,
        )
        p_label = self.iso_info.persistence_label if self.iso_info else "writable"
        return WriteJobOptions(
            boot_selection=self.boot_combo.currentData(),
            iso_path=self.selected_iso_path,
            write_mode=write_mode,
            windows_image_option=self.win_opt_combo.currentData(),
            windows_customize=win_cust,
            persistent_size_mb=self.persist_spin.value() if self.persist_widget.isVisible() else 0,
            persistence_label=p_label,
            verify_after_write=self.verify_chk.isChecked(),
            format_options=fmt,
        )

    def _on_close_or_cancel(self) -> None:
        if self._worker and self._worker.isRunning():
            reply = QMessageBox.question(
                self,
                "Cancel Operation",
                "Cancelling now may leave the drive in an unusable state.\nCancel anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._worker.cancel()
                self.status_lbl.setText("Cancelling…")
                self.close_btn.setEnabled(False)
        else:
            self.close()

    def _set_working(self, active: bool) -> None:
        for widget in (
            self.device_combo,
            self.refresh_btn,
            self.boot_combo,
            self.select_btn,
            self.scheme_combo,
            self.target_combo,
            self.label_edit,
            self.fs_combo,
            self.cluster_combo,
            self.adv_drive_panel,
            self.adv_fmt_panel,
        ):
            widget.setEnabled(not active)
        self.start_btn.setEnabled(not active)
        self.close_btn.setText("CANCEL" if active else "CLOSE")
        self.close_btn.setEnabled(True)
        if active:
            self.progress_bar.setValue(0)
            self.progress_bar.setFormat("%p%")
            self.status_lbl.setText("Starting…")

    def _on_stage_changed(self, stage: str) -> None:
        logger.info(f"Stage -> {stage}")

    def _on_progress(self, pct: int, msg: str) -> None:
        self.progress_bar.setValue(pct)
        self.progress_bar.setFormat(f"{pct}% — {msg}")
        self.status_lbl.setText(msg)

    def _on_finished(self, success: bool, msg: str) -> None:
        self._worker = None
        self._set_working(False)
        self._update_start_enabled()
        self.progress_bar.setValue(100 if success else 0)
        self.progress_bar.setFormat("READY" if success else "FAILED")
        self.status_lbl.setText(msg)
        if success:
            QMessageBox.information(self, "SmartBoot", msg)
        else:
            QMessageBox.warning(self, "SmartBoot", msg)

    def _open_checksum_dialog(self) -> None:
        if not self.selected_iso_path or not os.path.isfile(self.selected_iso_path):
            QMessageBox.information(self, "Checksums", "Select an ISO or image file first.")
            return
        dlg = ChecksumDialog(self.iso_manager, self.selected_iso_path, self)
        dlg.exec()

    def _show_log_dialog(self) -> None:
        self._log_dialog.show()
        self._log_dialog.raise_()
        self._log_dialog.activateWindow()

    @staticmethod
    def _set_combo_by_data(combo: QComboBox, target_data) -> None:
        for i in range(combo.count()):
            if combo.itemData(i) == target_data:
                combo.setCurrentIndex(i)
                return

    def closeEvent(self, event) -> None:
        if self._worker and self._worker.isRunning():
            event.ignore()
            self._on_close_or_cancel()
            return
        self._save_settings()
        self._poll_timer.stop()
        if self._refresh_worker and self._refresh_worker.isRunning():
            self._refresh_worker.wait(1500)
        if self._iso_worker and self._iso_worker.isRunning():
            self._iso_worker.wait(1500)
        self._log_dialog.cleanup()
        super().closeEvent(event)
